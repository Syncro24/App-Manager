#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ran
# This program is free software: you can redistribute it and/or modify it under the terms of
# the GNU General Public License as published by the Free Software Foundation, either
# version 3 of the License, or (at your option) any later version. See the LICENSE file.
"""
App Manager - a small "Apps & features" style manager for Linux desktops.

  Installed tab : your apps (pacman packages with a launcher entry + Flatpaks),
                  search, sort, multi-select, details, uninstall with a preview.
  Get apps tab  : search official repos, Flathub and (optionally) the AUR, see where
                  each result comes from and how trustworthy it is, preview, install.
  From file tab : install things you downloaded in a browser (AppImage, .pkg.tar.zst,
                  Flatpak files) and find safer versions of .deb / .rpm downloads.
  Storage tab   : drives and usage bars, USB mount/eject, SMART health, one-click cleanup.

It is a standalone program. It installs into ~/.local and does not touch any
desktop-shell files, so shell updates / reinstalls cannot wipe it.

    python3 app_manager.py --install      install launcher entry + command
    python3 app_manager.py --uninstall    remove them again
    python3 app_manager.py                just run it

Needs: python3 + tk   (Arch: sudo pacman -S tk)
AUR installs additionally need an AUR helper (paru or yay).
"""
from __future__ import annotations

import fnmatch
import configparser
import glob
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # allow --help / --install without Tk
    tk = ttk = messagebox = filedialog = None

APP_NAME = "App Manager"
VERSION = "0.5.0"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "app-manager"
CONFIG_PATH = CONFIG_DIR / "config.json"
INSTALL_DIR = Path.home() / ".local/share/app-manager"
BIN_PATH = Path.home() / ".local/bin/app-manager"
DESKTOP_PATH = Path.home() / ".local/share/applications/app-manager.desktop"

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


# ----------------------------------------------------------------------------
# Helpers (no GUI)
# ----------------------------------------------------------------------------
def run(cmd, **kw):
    """Run a command with a fixed English locale so output is parseable."""
    env = dict(os.environ, LC_ALL="C", LANG="C")
    return subprocess.run(cmd, capture_output=True, text=True, env=env, **kw)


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


def read_desktop(path: str) -> tuple[str, bool]:
    """Return (display name, hidden?) of a .desktop file."""
    name, hidden, in_entry = "", False, False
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
                elif line.lower() in ("nodisplay=true", "hidden=true"):
                    hidden = True
                elif line.startswith("Type=") and line[5:].strip() != "Application":
                    hidden = True
    except OSError:
        hidden = True
    return name, hidden


def pacman_app_names() -> dict[str, str]:
    """package -> launcher display name, for packages that ship a visible .desktop file."""
    files = sorted(glob.glob("/usr/share/applications/*.desktop"))
    if not files:
        return {}
    r = run(["pacman", "-Qo", *files])
    names: dict[str, str] = {}
    for line in r.stdout.splitlines():
        m = re.match(r"^(.*) is owned by (\S+) ", line)
        if not m:
            continue
        name, hidden = read_desktop(m.group(1))
        if not hidden:
            names.setdefault(m.group(2), name or m.group(2))
    return names


def load_pacman() -> list[dict]:
    if not shutil.which("pacman"):
        return []
    r = run(["pacman", "-Qi"])
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or "pacman -Qi failed")
    app_names = pacman_app_names()
    rows = []
    for f in parse_pacman_qi(r.stdout):
        pkg = f["Name"]
        rows.append({
            "source": "pacman", "id": pkg, "installation": "",
            "name": app_names.get(pkg, pkg), "is_app": pkg in app_names,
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


def has_polkit_agent() -> bool:
    pat = ("polkit-gnome|polkit-kde|hyprpolkitagent|lxqt-policykit|lxpolkit|"
           "polkit-mate|soteria|polkit-.*agent")
    if not shutil.which("pgrep"):
        return False
    return subprocess.run(["pgrep", "-if", pat], capture_output=True).returncode == 0


def find_terminal() -> list[str] | None:
    """Return the argv prefix that runs `bash -c SCRIPT` when SCRIPT is appended."""
    candidates = [os.environ.get("TERMINAL", ""), "kitty", "foot", "alacritty", "wezterm",
                  "konsole", "gnome-terminal", "xfce4-terminal", "xterm"]
    for term in candidates:
        if not term or not shutil.which(term):
            continue
        name = os.path.basename(term)
        if name == "foot":
            return [term, "bash", "-c"]
        if name == "wezterm":
            return [term, "start", "--", "bash", "-c"]
        if name in ("gnome-terminal", "xfce4-terminal"):
            return [term, "--", "bash", "-c"]
        return [term, "-e", "bash", "-c"]
    return None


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
    r = run(["pacman", "-Ss", "--", *terms])
    return parse_pacman_ss(r.stdout)  # exit code 1 simply means "no matches"


def search_flathub(terms: list[str]) -> list[dict]:
    if not shutil.which("flatpak") or not terms:
        return []
    r = run(["flatpak", "search", "--columns=application,name,description,version,remotes",
             " ".join(terms)])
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
    req = urllib.request.Request(url, headers={"User-Agent": f"app-manager/{VERSION}"})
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
    req = urllib.request.Request(url, headers={"User-Agent": f"app-manager/{VERSION}"})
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
        cmd = ["pkexec", *cmd]
    r = run(cmd)  # smartctl's exit code is a bit mask, so judge by its output instead
    h = parse_smart(r.stdout) if r.stdout.strip() else None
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


def orphan_packages() -> tuple[list[str], int]:
    if not shutil.which("pacman"):
        return [], 0
    names = run(["pacman", "-Qdtq"]).stdout.split()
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
        out.append(("A Windows program. It needs Wine or Bottles; App Manager can't install it.",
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
            "name": info["name"], "is_app": True, "version": "",
            "size": st.st_size if st else 0,
            "date": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)) if st else "",
            "reason": "", "required_by": "None",
            "desc": "AppImage" + ("" if st else " (the file is missing; uninstall to tidy up)"),
        })
    return rows


# ----------------------------------------------------------------------------
# Self install
# ----------------------------------------------------------------------------
DESKTOP_ENTRY = """[Desktop Entry]
Type=Application
Name=App Manager
GenericName=Install and uninstall apps
Comment=See your installed apps, remove the ones you don't need, find new ones, and manage drives
Exec={exec}
Icon=system-software-install
Terminal=false
Categories=System;Settings;PackageManager;
Keywords=uninstall;install;apps;packages;remove;pacman;flatpak;aur;appimage;deb;software;drive;disk;storage;usb;cleanup;
"""


def install_self() -> None:
    src = Path(__file__).resolve()
    dest = INSTALL_DIR / "app-manager.py"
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
    print("Open it from the app launcher (search 'App Manager') or run: app-manager")


def uninstall_self() -> None:
    for p in (DESKTOP_PATH, BIN_PATH):
        p.unlink(missing_ok=True)
    shutil.rmtree(INSTALL_DIR, ignore_errors=True)
    print("App Manager removed (settings in ~/.config/app-manager were left alone).")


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
    s.map("Treeview.Heading", background=[("active", PANEL)])
    s.map("Treeview", background=[("selected", SEL)], foreground=[("selected", FG)])
    s.configure("TEntry", fieldbackground=PANEL, foreground=FG, insertcolor=FG, padding=6)
    s.configure("TCombobox", fieldbackground=PANEL, background=PANEL, foreground=FG,
                arrowcolor=FG, padding=5)
    s.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", FG)],
          selectbackground=[("readonly", PANEL)], selectforeground=[("readonly", FG)])
    s.configure("TButton", background=PANEL, foreground=FG, padding=(12, 6), borderwidth=0)
    s.map("TButton", background=[("active", SEL), ("disabled", BG)],
          foreground=[("disabled", MUTED)])
    s.configure("Tab.TButton", background=PANEL, foreground=SOFT, padding=(18, 7))
    s.configure("TabOn.TButton", background=SEL, foreground=FG, padding=(18, 7),
                font=("Sans", 10, "bold"))
    s.map("Tab.TButton", background=[("active", SEL)])
    s.map("TabOn.TButton", background=[("active", SEL)])
    s.configure("Nav.TButton", background=PANEL, foreground=SOFT, anchor="w", padding=(14, 10))
    s.configure("NavOn.TButton", background=SEL, foreground=FG, anchor="w", padding=(14, 10),
                font=("Sans", 10, "bold"))
    s.map("Nav.TButton", background=[("active", SEL)])
    s.map("NavOn.TButton", background=[("active", SEL)])
    s.configure("Danger.TButton", background=DANGER, foreground="#ffffff",
                font=("Sans", 10, "bold"))
    s.map("Danger.TButton", background=[("active", "#e0566b"), ("disabled", PANEL)],
          foreground=[("disabled", MUTED)])
    s.configure("Accent.TButton", background=ACCENT, foreground=BG, font=("Sans", 10, "bold"))
    s.map("Accent.TButton", background=[("active", "#9bb4ff"), ("disabled", PANEL)],
          foreground=[("disabled", MUTED)])
    s.configure("TCheckbutton", background=BG, foreground=FG)
    s.map("TCheckbutton", background=[("active", BG)])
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


class ConfirmDialog(tk.Toplevel if tk else object):
    """Uninstall confirmation: shows exactly what will be removed."""

    def __init__(self, parent, text: str, has_flatpak: bool, pkexec_default: bool,
                 needs_root: bool):
        super().__init__(parent)
        self.title("Confirm uninstall")
        self.configure(bg=BG)
        self.transient(parent)
        self.result = None
        self.delete_data = tk.BooleanVar(value=False)
        self.unused = tk.BooleanVar(value=True)
        self.use_pkexec = tk.BooleanVar(value=pkexec_default)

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
            ttk.Checkbutton(
                self, variable=self.use_pkexec,
                text="Ask for my password in a popup (needs a polkit agent).\n"
                     "Untick to open a terminal and use sudo instead.",
            ).pack(anchor="w", padx=16, pady=(10, 0))

        row = ttk.Frame(self)
        row.pack(fill="x", padx=16, pady=14)
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(row, text="Uninstall", style="Danger.TButton", command=self._ok).pack(
            side="right", padx=(0, 8))
        self.bind("<Escape>", lambda _e: self.destroy())
        self.grab_set()
        self.focus_set()

    def _ok(self):
        self.result = {"delete_data": self.delete_data.get(), "unused": self.unused.get(),
                       "pkexec": self.use_pkexec.get()}
        self.destroy()


class InstallDialog(tk.Toplevel if tk else object):
    """Install confirmation: what will be fetched, where from, and the AUR safety step."""

    def __init__(self, parent, text: str, needs_root: bool, pkexec_default: bool,
                 aur_rows: list[dict], view_cb, warn: str | None = None,
                 ack_text: str | None = None):
        super().__init__(parent)
        self.title("Confirm install")
        self.configure(bg=BG)
        self.transient(parent)
        self.result = None
        self.use_pkexec = tk.BooleanVar(value=pkexec_default)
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
            ttk.Checkbutton(
                self, variable=self.use_pkexec,
                text="Ask for my password in a popup (needs a polkit agent).\n"
                     "Untick to open a terminal and use sudo instead.",
            ).pack(anchor="w", padx=16, pady=(10, 0))

        row = ttk.Frame(self)
        row.pack(fill="x", padx=16, pady=14)
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="right")
        self.ok_btn = ttk.Button(row, text="Install", style="Accent.TButton", command=self._ok)
        self.ok_btn.pack(side="right", padx=(0, 8))
        self._sync()
        self.bind("<Escape>", lambda _e: self.destroy())
        self.grab_set()
        self.focus_set()

    def _sync(self):
        self.ok_btn.state(["!disabled"] if self.ack.get() else ["disabled"])

    def _ok(self):
        self.result = {"pkexec": self.use_pkexec.get()}
        self.destroy()


class LogWindow(tk.Toplevel if tk else object):
    def __init__(self, parent, title="Working…"):
        super().__init__(parent)
        self.title(title)
        self.configure(bg=BG)
        self.geometry("720x380")
        self.text = make_textbox(self, font=("Monospace", 9))
        self.text.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        self.close_btn = ttk.Button(self, text="Close", command=self.destroy)
        self.close_btn.pack(anchor="e", padx=12, pady=(0, 12))
        self.close_btn.state(["disabled"])

    def write(self, s: str):
        self.text.insert("end", s)
        self.text.see("end")

    def finish(self, ok: bool, terminal: bool = False):
        if terminal:
            self.title("Finished")
            self.write("\nThe terminal was closed. Your app list is being refreshed.\n")
        else:
            self.title("Done" if ok else "Finished with errors")
            self.write("\n✔ Done.\n" if ok else "\n⚠ Something reported an error - see above.\n")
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


COLUMNS = (
    ("name", "Name", 260, "w"),
    ("id", "Package", 190, "w"),
    ("version", "Version", 110, "w"),
    ("size", "Size", 90, "e"),
    ("date", "Installed", 100, "w"),
    ("source", "Source", 80, "w"),
)
SORT_KEYS = {
    "name": lambda r: r["name"].lower(),
    "id": lambda r: r["id"].lower(),
    "version": lambda r: r["version"],
    "size": lambda r: r["size"],
    "date": lambda r: r["date"],
    "source": lambda r: (r["source"], r["name"].lower()),
}
GET_COLUMNS = (
    ("name", "Name", 190, "w"),
    ("desc", "Description", 280, "w"),
    ("source", "Source", 130, "w"),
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
        self.by_iid: dict[str, dict] = {}
        self.sort_col, self.sort_rev = "name", False
        self.jobs: queue.Queue = queue.Queue()
        self.mode = "installed"
        self.search_token = 0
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
        tk.Label(side, text="App Manager", bg=PANEL, fg=FG, font=("Sans", 12, "bold"),
                 anchor="w").pack(fill="x", padx=16, pady=(18, 12))
        self.tab_btns = {}
        for key, label in (("installed", "Installed"), ("get", "Get apps"), ("file", "From file"),
                           ("storage", "Storage")):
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
        body = ttk.Frame(self)
        body.pack(side="left", fill="both", expand=True)
        self.page_installed = ttk.Frame(body)
        self.page_get = ttk.Frame(body)
        self.page_file = ttk.Frame(body)
        self.page_storage = ttk.Frame(body)
        self._build_installed(self.page_installed)
        self._build_get(self.page_get)
        self._build_file(self.page_file)
        self._build_storage(self.page_storage)
        self.set_mode("installed")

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
        top = ttk.Frame(p)
        top.pack(fill="x", padx=14, pady=(10, 8))
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.refresh_table())
        self.search_entry = ttk.Entry(top, textvariable=self.search, width=34)
        self.search_entry.pack(side="left")
        self.search_entry.bind("<Escape>", lambda _e: self.search.set(""))
        self.view = tk.StringVar(value="Apps")
        self.source = tk.StringVar(value="All sources")
        for var, values, width in ((self.view, ("Apps", "All packages"), 13),
                                   (self.source, ("All sources", "Native (pacman)", "Flatpak", "AppImage"), 15)):
            cb = ttk.Combobox(top, textvariable=var, values=values, state="readonly", width=width)
            cb.pack(side="left", padx=(8, 0))
            cb.bind("<<ComboboxSelected>>", lambda _e: self.refresh_table())
        ttk.Button(top, text="Refresh (F5)", command=self.reload).pack(side="right")

        mid = ttk.Frame(p)
        mid.pack(fill="both", expand=True, padx=14)
        self.tree = ttk.Treeview(mid, columns=[c[0] for c in COLUMNS], show="headings",
                                 selectmode="extended")
        for cid, title, width, anchor in COLUMNS:
            self.tree.heading(cid, text=title, command=lambda c=cid: self.sort_by(c))
            self.tree.column(cid, width=width, anchor=anchor, stretch=(cid == "name"))
        sb = AutoScrollbar(mid, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_details())
        self.tree.bind("<Delete>", lambda _e: self.uninstall())

        self.details = make_textbox(p, height=7, state="disabled")
        self.details.pack(fill="x", padx=14, pady=(8, 0))

        bottom = ttk.Frame(p)
        bottom.pack(fill="x", padx=14, pady=10)
        self.status = tk.StringVar(value="Loading…")
        ttk.Label(bottom, textvariable=self.status, style="Muted.TLabel").pack(side="left")
        self.btn_remove = ttk.Button(bottom, text="Uninstall", style="Danger.TButton",
                                     command=self.uninstall)
        self.btn_remove.pack(side="right")
        self.btn_remove.state(["disabled"])

    def _build_get(self, p):
        top = ttk.Frame(p)
        top.pack(fill="x", padx=14, pady=(10, 8))
        self.q = tk.StringVar()
        self.get_entry = ttk.Entry(top, textvariable=self.q, width=34)
        self.get_entry.pack(side="left")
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

        mid = ttk.Frame(p)
        mid.pack(fill="both", expand=True, padx=14)
        self.gtree = ttk.Treeview(mid, columns=[c[0] for c in GET_COLUMNS], show="headings",
                                  selectmode="extended")
        for cid, title, width, anchor in GET_COLUMNS:
            self.gtree.heading(cid, text=title)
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
        self.gtree.bind("<<TreeviewSelect>>", lambda _e: self.show_get_details())
        self.gtree.bind("<Return>", lambda _e: self.install_selected())

        self.gdetails = make_textbox(p, height=6, state="disabled")
        self.gdetails.tag_configure("bold", font=("Sans", 11, "bold"))
        self.gdetails.tag_configure("soft", foreground=SOFT)
        self.gdetails.tag_configure("warn", foreground=C_AUR)
        self.gdetails.pack(fill="x", padx=14, pady=(8, 0))

        bottom = ttk.Frame(p)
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

    # -- thread -> UI plumbing -----------------------------------------------
    def _poll(self):
        try:
            while True:
                self.jobs.get_nowait()()
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # -- installed: data -----------------------------------------------------
    def reload(self):
        self.status.set("Loading…")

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
        self.update_sidebar_disk()
        if self.raw_search:
            self.show_results()  # refresh "Installed ✓" marks

    def installed_ids(self) -> set[str]:
        return {r["id"] for r in self.rows}

    def visible_rows(self) -> list[dict]:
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
            if q and q not in f'{r["name"]} {r["id"]} {r["desc"]}'.lower():
                continue
            out.append(r)
        out.sort(key=SORT_KEYS[self.sort_col], reverse=self.sort_rev)
        return out

    def refresh_table(self):
        keep = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        self.by_iid.clear()
        rows = self.visible_rows()
        for r in rows:
            iid = f'{r["source"]}|{r["installation"]}|{r["id"]}'
            self.by_iid[iid] = r
            self.tree.insert("", "end", iid=iid, values=(
                r["name"], r["id"], r["version"], human(r["size"]) if r["size"] else "",
                r["date"] or "—", {"flatpak": "Flatpak", "appimage": "AppImage"}.get(
                    r["source"], "pacman")))
        still = [i for i in keep if i in self.by_iid]
        if still:
            self.tree.selection_set(still)
        total = sum(r["size"] for r in rows)
        self.status.set(f"{len(rows)} items · {human(total)}")
        self.show_details()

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
            t.insert("end", f"\nSize: {human(r['size']) if r['size'] else 'unknown'}")
            if r["source"] == "pacman":
                t.insert("end", f"   ·   Installed: {r['date']}   ·   {r['reason']}")
                if r["required_by"] not in ("None", ""):
                    t.insert("end", f"\nRequired by: {r['required_by']}  "
                                    "(pacman will refuse to remove it)")
                if is_protected(r["id"]):
                    t.insert("end", "\nProtected: this app can't be removed from here.")
            elif r["source"] == "appimage":
                t.insert("end", f"   ·   AppImage: {r['id']}")
            else:
                t.insert("end", f"   ·   Flatpak ({r['installation']})")
        t.configure(state="disabled")
        self.btn_remove.state(["!disabled"] if sel else ["disabled"])

    # -- installed: uninstall ------------------------------------------------
    def uninstall(self):
        sel = [self.by_iid[i] for i in self.tree.selection() if i in self.by_iid]
        if not sel:
            return
        pac = [r["id"] for r in sel if r["source"] == "pacman"]
        fps = [r for r in sel if r["source"] == "flatpak"]
        ais = [r for r in sel if r["source"] == "appimage"]
        self.confirm_and_remove(pac, fps, ais)

    def confirm_and_remove(self, pac, fps, ais=()):
        targets, note = list(pac), ""
        if pac:
            r = run(["pacman", "-Rnsp", "--print-format", "%n", "--", *pac])
            if r.returncode == 0:
                targets = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
            elif "root" not in r.stderr.lower():
                messagebox.showerror(
                    APP_NAME, "pacman won't remove this:\n\n" + (r.stderr.strip() or r.stdout.strip()))
                return
            else:
                note = "\n(Couldn't preview dependencies without root.)"
        bad = [t for t in targets if is_protected(t)]
        if bad:
            messagebox.showwarning(
                APP_NAME, "This would remove protected system/desktop packages:\n\n  "
                + "\n  ".join(bad) + "\n\nNothing was changed. Use a terminal if you really mean it.")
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
        default_pkexec = self.cfg.get("use_pkexec", has_polkit_agent())

        dlg = ConfirmDialog(self, "\n".join(lines), bool(fps), default_pkexec, needs_root)
        self.wait_window(dlg)
        if not dlg.result:
            return
        self.cfg["use_pkexec"] = dlg.result["pkexec"]
        save_config(self.cfg)
        self.run_uninstall(pac, fps, dlg.result, ais)

    def run_uninstall(self, pac, fps, opts, ais=()):
        use_pkexec = opts["pkexec"] and bool(shutil.which("pkexec"))
        root_cmds, user_cmds, scopes = [], [], {}
        if pac:
            root_cmds.append(["pacman", "-Rns"] + (["--noconfirm"] if use_pkexec else [])
                             + ["--", *pac])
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
        self.execute(user_cmds, root_cmds, [], use_pkexec, "Uninstalling…")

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
        self.search_token += 1
        tok = self.search_token
        use_aur = self.include_aur.get()
        self.g_status.set(f"Searching for “{query}”…")

        def work():
            errors, repo, fps, aur = [], [], [], []
            for label, fn, store in (("repos", search_repos, "repo"),
                                     ("Flathub", search_flathub, "fp"),
                                     ("AUR", search_aur, "aur")):
                if store == "aur" and not use_aur:
                    continue
                try:
                    found = fn(terms)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{label} unavailable ({exc})")
                    continue
                if store == "repo":
                    repo = found
                elif store == "fp":
                    fps = found
                else:
                    aur = found
            self.jobs.put(lambda: self._results_in(tok, (query, repo, fps, aur, errors, use_aur)))

        threading.Thread(target=work, daemon=True).start()

    def _results_in(self, tok, raw):
        if tok != self.search_token:
            return  # a newer search is running
        self.raw_search = raw
        self.show_results()

    def show_results(self):
        if not self.raw_search:
            return
        query, repo, fps, aur, errors, aur_used = self.raw_search
        res = build_results(query, repo, fps, aur, self.installed_ids())
        src = self.get_source.get()
        if src == "Official repos":
            res = [r for r in res if r["source"] == "repo"]
        elif src == "Flathub":
            res = [r for r in res if r["source"] == "flatpak"]
        res = res[:80]
        self.gtree.delete(*self.gtree.get_children())
        self.results.clear()
        for i, r in enumerate(res):
            iid = f"{i}|{r['source']}|{r['id']}"
            self.results[iid] = r
            tags = ("installed",) if r["installed"] else (r["tag"],)
            desc = (r["desc"][:90] + "…") if len(r["desc"]) > 90 else r["desc"]
            self.gtree.insert("", "end", iid=iid, tags=tags, values=(
                r["name"], desc, r["label"], r["version"], r["trust"],
                "Installed ✓" if r["installed"] else "Install"))
        msg = f"{len(res)} results for “{query}”" + (" · AUR included" if aur_used else "")
        if errors:
            msg += " · " + "; ".join(errors)
        self.g_status.set(msg)
        self.show_get_details()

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
                messagebox.showerror(
                    APP_NAME, "Installing from the AUR needs a helper such as paru or yay, "
                              "and none was found.\n\nOn CachyOS: sudo pacman -S paru")
                return

        lines, needs_root = [], False
        if repo:
            names = [r["id"] for r in repo]
            ok, entries, err = preview_repo_install(names)
            if not ok and "root" not in err.lower():
                messagebox.showerror(APP_NAME, "pacman can't install this:\n\n" + err)
                return
            needs_root = True
            lines.append("Packages from repositories (pacman):")
            lines += [f"  • {r['id']}   [{r['label']}]" for r in repo]
            if ok:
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
            lines.append("  A terminal will open for the build, your password and any prompts.")

        default_pkexec = self.cfg.get("use_pkexec", has_polkit_agent())
        dlg = InstallDialog(self, "\n".join(lines), needs_root, default_pkexec, aur,
                            self.view_pkgbuilds)
        self.wait_window(dlg)
        if not dlg.result:
            return
        self.cfg["use_pkexec"] = dlg.result["pkexec"]
        save_config(self.cfg)

        use_pkexec = dlg.result["pkexec"] and bool(shutil.which("pkexec"))
        root_cmds, user_cmds, aur_cmds = [], [], []
        if repo:
            root_cmds.append(["pacman", "-S", "--needed"]
                             + (["--noconfirm"] if use_pkexec else []) + ["--", *names])
        for r in fps:
            scope, root = flatpak_remote_scope(r["remote"])
            cmd = ["flatpak", "install", scope, "-y", "--noninteractive", r["remote"], r["id"]]
            (root_cmds if root else user_cmds).append(cmd)
        if aur:
            aur_cmds.append([helper, "-S", "--needed", "--", *[r["id"] for r in aur]])
        self.execute(user_cmds, root_cmds, aur_cmds, use_pkexec, "Installing…")

    # -- from file -----------------------------------------------------------
    def _build_file(self, p):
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
            self.ftree.heading(cid, text=title)
            self.ftree.column(cid, width=width, anchor=anchor, stretch=(cid == "name"))
        sb = AutoScrollbar(mid, command=self.ftree.yview)
        self.ftree.configure(yscrollcommand=sb.set)
        self.ftree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.ftree.bind("<<TreeviewSelect>>", lambda _e: self.show_file_details())
        self.ftree.bind("<Return>", lambda _e: self.install_file())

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
            messagebox.showerror(APP_NAME, f"That file doesn't exist:\n{path}")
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
        default_pkexec = self.cfg.get("use_pkexec", has_polkit_agent())
        info = [t for t, st in (self.file_info.get(path) or []) if st != "warn" and
                not t.startswith(("SHA-256", "Downloaded"))]
        if kind == "appimage":
            lines = [f"AppImage: {r['name']}",
                     f"It will be moved to {APPIMAGE_DIR} and get a launcher entry.",
                     "It will show up in the Installed tab so you can uninstall it later."]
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
        dlg = InstallDialog(self, "\n".join(lines), needs_root, default_pkexec, [], None,
                            warn=warn, ack_text="I trust where this file came from")
        self.wait_window(dlg)
        if not dlg.result:
            return
        if needs_root:
            self.cfg["use_pkexec"] = dlg.result["pkexec"]
            save_config(self.cfg)
        use_pkexec = bool(needs_root and dlg.result["pkexec"] and shutil.which("pkexec"))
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
            cmd = ["pacman", "-U"] + (["--noconfirm"] if use_pkexec else []) + ["--", path]
            self.execute([], [cmd], [], use_pkexec, "Installing…")
        else:
            flag = "--from" if kind == "flatpakref" else "--bundle"
            self.execute([["flatpak", "install", "--user", "-y", "--noninteractive", flag, path]],
                         [], [], False, "Installing…")

    def _appimage_failed(self, msg):
        self.f_status.set("")
        messagebox.showerror(APP_NAME, msg)

    def _appimage_done(self, name, dest):
        messagebox.showinfo(
            APP_NAME, f"{name} is installed.\n\nFind it in your launcher (it can take a moment "
                      f"to appear), or in the Installed tab.\nFile: {dest}")
        self.reload()
        self.refresh_downloads()

    # -- storage -------------------------------------------------------------
    def _build_storage(self, p):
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
        use_pkexec = bool(self.cfg.get("use_pkexec", has_polkit_agent())
                          and shutil.which("pkexec"))
        self.execute(user, root, [], use_pkexec, "Cleaning…")

    def reclaim_action(self, it):
        iid = it["id"]
        if iid == "orphans":
            self.confirm_and_remove(it["names"], [])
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
        self.execute(user, [], [], False, "Cleaning caches…")

    def render_drives(self):
        for w in self.drives_frame.winfo_children():
            w.destroy()
        if not self.drives:
            L(self.drives_frame, "No drives found (is lsblk installed?).", fg=MUTED, bg=BG).pack(
                fill="x")
        for d in self.drives:
            self._drive_card(d)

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
        messagebox.showerror(APP_NAME, out or "That didn't work.")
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
            messagebox.showwarning(APP_NAME, "That's a system mount and can't be unmounted here.")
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
            messagebox.showwarning(APP_NAME, "That drive holds a system mount.")
            return
        if not messagebox.askyesno(APP_NAME, f"Safely eject {d['model']}?"):
            return
        steps = [["unmount", "-b", p["path"]] for p in mounted]
        steps.append(["power-off", "-b", d["path"]])
        self._udisks_job(steps, f"Ejected {d['model']}. It's safe to unplug.")

    def check_health(self, d):
        self.health[d["path"]] = "checking"
        self.render_drives()
        via = bool(self.cfg.get("use_pkexec", has_polkit_agent()))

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
    def execute(self, user_cmds, root_cmds, aur_cmds, use_pkexec, title):
        """user_cmds run directly, root_cmds via pkexec (or a sudo terminal),
        aur_cmds always in a terminal (they need prompts)."""
        log = LogWindow(self, title)

        def emit(s):
            self.jobs.put(lambda: log.write(s))

        def stream(cmd) -> int:
            emit("$ " + shlex.join(cmd) + "\n")
            try:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1)
            except OSError as exc:
                emit(f"{exc}\n")
                return 1
            for line in p.stdout:
                emit(line)
            return p.wait()

        def work():
            ok, used_terminal = True, False
            for cmd in user_cmds:
                ok &= stream(cmd) == 0
            term_cmds = []
            if root_cmds:
                if use_pkexec:
                    for cmd in root_cmds:
                        rc = stream(["pkexec", *cmd])
                        if rc in (126, 127):
                            emit("Authentication was cancelled or no polkit agent is running.\n"
                                 "Try again with the password-popup option unticked.\n")
                        elif rc != 0 and cmd[:2] == ["pacman", "-S"]:
                            emit("\nIf you see 404 errors, your package list is out of date: "
                                 "update the system first (sudo pacman -Syu).\n")
                        ok &= rc == 0
                else:
                    term_cmds += ["sudo " + shlex.join(c) for c in root_cmds]
            term_cmds += [shlex.join(c) for c in aur_cmds]
            if term_cmds:
                term = find_terminal()
                if not term:
                    emit("No terminal found. Set $TERMINAL or install kitty/foot/alacritty.\n")
                    ok = False
                else:
                    script = "; ".join(term_cmds) + '; echo; read -rp "Finished. Press Enter to close… "'
                    emit("Opened a terminal - follow the prompts there.\n")
                    subprocess.run(term + [script])
                    used_terminal = True
            self.jobs.put(lambda: log.finish(ok, terminal=used_terminal and ok))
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
