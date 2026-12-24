import json
import os
import re
from pathlib import Path

from conftest import Result

QI = """Name            : firefox
Version         : 130.0-1
Description     : Fast, Private & Safe Web Browser
Optional Deps   : ffmpeg: video
                  pulse: audio
Required By     : None
Installed Size  : 255.64 MiB
Install Date    : Sun 03 Nov 2024 10:20:30 AM PST
Install Reason  : Explicitly installed

Name            : zlib
Version         : 1:1.3-2
Required By     : python  firefox
Installed Size  : 330.00 KiB
Install Date    : Sun Nov  3 10:20:30 2024
Install Reason  : Installed as a dependency for another package
"""


def test_version_matches_pyproject(am):
    root = Path(am.__file__).parent
    text = (root / "pyproject.toml").read_text()
    assert re.search(rf'^version = "{re.escape(am.VERSION)}"', text, re.M)


def test_parse_pacman_qi_dates_and_sizes(am):
    pk = am.parse_pacman_qi(QI)
    assert [p["Name"] for p in pk] == ["firefox", "zlib"]
    assert pk[0]["Optional Deps"] == "ffmpeg: video pulse: audio"
    assert am.parse_date(pk[0]["Install Date"]) == "2024-11-03"
    assert am.parse_date(pk[1]["Install Date"]) == "2024-11-03"
    assert am.parse_size("255.64 MiB") == int(255.64 * 1024 ** 2)
    assert am.parse_size("1.2\xa0GB") == 1_200_000_000
    assert am.human(330 * 1024) == "330.0 KiB"


def test_load_all_filters_hidden_launchers(am, monkeypatch, tmp_path):
    shown = tmp_path / "a.desktop"
    shown.write_text("[Desktop Entry]\nType=Application\nName=Firefox\nName[de]=X\nCategories=Network;WebBrowser;\n")
    hidden = tmp_path / "b.desktop"
    hidden.write_text("[Desktop Entry]\nType=Application\nName=Helper\nNoDisplay=true\n")

    def fake_run(cmd, **kw):
        if cmd[:2] == ["pacman", "-Qo"]:
            return Result(f"{shown} is owned by firefox 1-1\n{hidden} is owned by zlib 1-1\n")
        if cmd[:2] == ["pacman", "-Qi"]:
            return Result(QI)
        if cmd[0] == "flatpak":
            return Result("Application ID\tName\norg.x.App\tX App\t1.0\t1.2\xa0GB\tuser\tA thing\n")
        return Result("", 1)

    monkeypatch.setattr(am, "run", fake_run)
    monkeypatch.setattr(am.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(am.glob, "glob", lambda pattern: [str(shown), str(hidden)])
    monkeypatch.setattr(am, "DESKTOP_DIR", tmp_path / "none")
    rows = {r["id"]: r for r in am.load_all()}
    assert rows["firefox"]["is_app"] and rows["firefox"]["name"] == "Firefox"
    assert not rows["zlib"]["is_app"] and rows["zlib"]["category"] == ""
    assert rows["firefox"]["category"] == "Internet" and rows["firefox"]["desktop_file"] == str(shown)
    assert rows["org.x.App"]["category"] == "Other"          # Flatpak with no exported launcher here
    assert rows["org.x.App"]["size"] == 1_200_000_000 and rows["org.x.App"]["installation"] == "user"


def test_protected_packages(am, monkeypatch):
    monkeypatch.setattr(am, "load_config", lambda: {"protected_extra": ["myshell*", 5]})
    for name in ("linux", "linux-cachyos", "pacman", "quickshell", "myshell-core"):
        assert am.is_protected(name), name
    for name in ("firefox", "vlc", "linuxqq"):
        assert not am.is_protected(name), name


SS = """extra/spotify-launcher 0.6.1-1 [installed]
    Client for Spotify's apt repository in Rust
extra/spotifyd 0.3.5-2
    An open source Spotify client
cachyos-v3/foo 1.0-1 (grp)  [installed: 0.9-1]
    A foo
    that wraps
chaotic-aur/spotify-bin 1:1.2-1
    Third party build
"""


def test_search_parsing_and_ranking(am, monkeypatch):
    repo = am.parse_pacman_ss(SS)
    assert [r["name"] for r in repo] == ["spotify-launcher", "spotifyd", "foo", "spotify-bin"]
    assert [r["installed"] for r in repo] == [True, False, True, False]
    assert repo[2]["desc"] == "A foo that wraps"
    assert [am.repo_kind(r["repo"]) for r in repo] == ["official", "official", "distro", "third"]
    assert am.search_terms("spotify  c++ ; rm") == ["spotify", "c++", "rm"]

    monkeypatch.setattr(am.shutil, "which", lambda name: "/usr/bin/" + name)
    flat = "com.spotify.Client\tSpotify\tMusic\t1.2.52\tflathub\nbad line\ncom.x.Other\tOther\td\t1\tfedora,flathub\n"
    monkeypatch.setattr(am, "run", lambda cmd, **kw: Result(flat))
    fp = am.search_flathub(["spotify"])
    assert [f["remote"] for f in fp] == ["flathub", "fedora"]

    now = 1_800_000_000
    payload = {"type": "search", "results": [
        {"Name": "spotify", "PackageBase": "spotify", "Description": "Music", "Version": "1:1.2-1",
         "NumVotes": 1204, "LastModified": now - 3 * 86400, "OutOfDate": None, "Maintainer": "bob"},
        {"Name": "spotify-adblock", "Description": "Adblock for Spotify", "Version": "1",
         "NumVotes": 38, "LastModified": now - 400 * 86400, "OutOfDate": 1, "Maintainer": None},
        {"Name": "unrelated", "Description": "nothing", "Version": "1", "NumVotes": 1,
         "LastModified": now}]}

    class Resp:
        def read(self):
            return json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(am.urllib.request, "urlopen", lambda req, timeout=0: Resp())
    aur = am.search_aur(["spotify"])
    assert [a["Name"] for a in aur] == ["spotify", "spotify-adblock"]

    res = am.build_results("spotify", repo, fp, aur, {"spotify-launcher"}, now=now)
    by = {r["id"]: r for r in res}
    exact = [r for r in res if r["name"].lower() == "spotify"]
    assert [r["source"] for r in exact] == ["flatpak", "aur"]          # same score: Flathub before AUR
    assert res[0] is exact[0]
    assert by["spotify-adblock"]["stale"] and "Out of date" in by["spotify-adblock"]["trust"]
    assert "orphaned" in by["spotify-adblock"]["trust"]
    assert by["spotify"]["trust"].startswith("★ 1,204") and "3 days ago" in by["spotify"]["trust"]
    assert by["spotify-launcher"]["installed"] and by["foo"]["installed"]
    assert by["spotify-bin"]["trust"] == "Third-party repo"


def test_relative_time(am):
    now = 1_800_000_000
    assert am.rel_time(now - 3 * 86400, now) == "3 days ago"
    assert am.rel_time(now - 2 * 31557600 - 10, now) == "2 years ago"
    assert am.rel_time(now - 30, now) == "just now"


def test_preview_repo_install(am, monkeypatch):
    monkeypatch.setattr(am, "run", lambda cmd, **kw: Result("firefox\t130.0-1\t70000000\ngtk3\t3.24-1\t5000000\n"))
    ok, entries, err = am.preview_repo_install(["firefox"])
    assert ok and entries == [("firefox", "130.0-1", 70_000_000), ("gtk3", "3.24-1", 5_000_000)]
    monkeypatch.setattr(am, "run", lambda cmd, **kw: Result("", 1, "target not found"))
    assert am.preview_repo_install(["nope"]) == (False, [], "target not found")


LSBLK = {"blockdevices": [
    {"name": "nvme0n1", "path": "/dev/nvme0n1", "model": "Samsung SSD  ", "size": 512110190592,
     "type": "disk", "mountpoints": [None], "rm": False, "rota": False, "tran": "nvme",
     "children": [
         {"name": "nvme0n1p1", "path": "/dev/nvme0n1p1", "size": 1073741824, "type": "part",
          "fstype": "vfat", "label": "EFI", "mountpoints": ["/boot"], "fsused": "131072000",
          "fssize": "1070000000"},
         {"name": "nvme0n1p2", "path": "/dev/nvme0n1p2", "size": 494000000000, "type": "part",
          "fstype": "btrfs", "mountpoints": ["/", "/home"], "fsused": 47500000000,
          "fssize": 494000000000},
         {"name": "nvme0n1p3", "path": "/dev/nvme0n1p3", "size": 8589934592, "type": "part",
          "fstype": "swap", "mountpoints": ["[SWAP]"], "fsused": None, "fssize": None}]},
    {"name": "sdb", "path": "/dev/sdb", "model": "Ultra", "size": 32000000000, "type": "disk",
     "rm": "1", "rota": "1", "tran": "usb", "mountpoints": [None],
     "children": [{"name": "sdb1", "path": "/dev/sdb1", "size": 31900000000, "type": "part",
                   "fstype": "exfat", "label": "USB", "mountpoints": ["/run/media/me/USB"],
                   "fsused": 12000000000, "fssize": 31000000000}]},
    {"name": "sdc", "path": "/dev/sdc", "model": None, "size": 16000000000, "type": "disk",
     "fstype": "vfat", "mountpoints": [None], "rm": True, "tran": "usb"},
    {"name": "loop0", "type": "loop", "size": 1}, {"name": "zram0", "type": "disk", "size": 1}]}


def test_lsblk_drives_and_usage(am):
    nvme, usb, bare = am.parse_lsblk(LSBLK)
    assert (nvme["kind"], nvme["removable"], nvme["model"]) == ("NVMe", False, "Samsung SSD")
    assert (usb["kind"], usb["removable"]) == ("USB", True)
    assert bare["model"] == "sdc" and bare["partitions"][0]["fstype"] == "vfat"   # no partition table
    assert am.drive_usage(nvme) == (131072000 + 47500000000, 1070000000 + 494000000000)
    assert am.drive_usage(usb) == (12000000000, 31000000000)
    colors = am.part_colors(nvme)
    assert len(set(colors.values())) == 3
    many = {"partitions": [{"path": f"/dev/x{i}"} for i in range(8)]}
    assert am.part_colors(many)["/dev/x6"] == am.PART_COLORS[0]               # palette wraps
    for mount in ("/", "/boot/efi", "[SWAP]", "/home"):
        assert am.is_system_mount(mount)
    assert not am.is_system_mount("/run/media/me/USB")


def test_smart_and_health(am):
    nvme = {"smart_status": {"passed": True}, "temperature": {"current": 38},
            "nvme_smart_health_information_log": {"percentage_used": 4, "power_on_hours": 1284}}
    h = am.parse_smart(json.dumps(nvme))
    assert am.health_verdict(h) == ("Healthy", "ok")
    assert am.health_chip(h)[0] == "Healthy · 38 °C · 4% worn · 1,284 h"
    ata = {"smart_status": {"passed": True},
           "ata_smart_attributes": {"table": [{"id": 5, "raw": {"value": 12}}]}}
    assert am.health_verdict(am.parse_smart(json.dumps(ata))) == ("Warning", "warn")
    assert am.health_verdict(am.parse_smart('{"smart_status": {"passed": false}}')) == ("Failing", "bad")
    assert am.parse_smart("garbage") is None and am.parse_smart("{}") is None
    assert am.health_verdict(None) == ("Unknown", "soft")


def test_reclaimable_scan(am, monkeypatch):
    assert am.parse_paccache("finished dry run: 12 candidates (disk space saved: 3.21 GiB)") == int(3.21 * 1024 ** 3)
    assert am.parse_paccache("no candidate packages found for pruning") == 0
    assert am.parse_journal_usage("Archived and active journals take up 1.1G in the file system.") == int(1.1 * 1024 ** 3)
    assert am.parse_journal_usage("nothing") == 0

    def fake_run(cmd, **kw):
        if cmd[0] == "paccache":
            return Result("finished dry run: 3 candidates (disk space saved: 3.0 GiB)")
        if cmd[:2] == ["pacman", "-Qdtq"]:
            return Result("liba\nlibb\n")
        if cmd[:2] == ["pacman", "-Qi"]:
            return Result("Name : liba\nInstalled Size : 300.00 MiB\n\nName : libb\nInstalled Size : 100.00 MiB\n")
        if cmd[0] == "journalctl":
            return Result("Archived and active journals take up 1.0G in the file system.")
        if cmd[0] == "du":
            return Result("1048576\t" + cmd[-1])
        return Result("", 1)

    monkeypatch.setattr(am, "run", fake_run)
    monkeypatch.setattr(am.os.path, "exists", lambda p: True)
    monkeypatch.setattr(am.shutil, "which", lambda name: "/usr/bin/" + name)
    by = {i["id"]: i for i in am.scan_reclaimable()}
    assert by["pkgcache"]["size"] == 3 * 1024 ** 3 and by["orphans"]["size"] == 400 * 1024 ** 2
    assert by["journal"]["size"] == 1024 ** 3 - am.JOURNAL_KEEP
    assert by["trash"]["size"] == 1048576 and by["flatpak"]["size"] is None
    assert by["appcache"]["action"] == "Review" and not by["appcache"]["safe"]
    monkeypatch.setattr(am.shutil, "which", lambda name: None if name == "paccache" else "/usr/bin/" + name)
    missing = {i["id"]: i for i in am.scan_reclaimable()}
    assert missing["pkgcache"]["available"] is False and missing["pkgcache"]["note"]


def test_file_classification_and_names(am):
    kinds = [am.classify_file(n) for n in (
        "a.AppImage", "x.pkg.tar.zst", "x.pkg.tar.zst.sig", "r.flatpakref", "b.flatpak",
        "d.deb", "r.rpm", "s.EXE", "n.txt")]
    assert kinds == ["appimage", "pacman", "other", "flatpakref", "flatpak", "deb", "rpm",
                     "windows", "other"]
    g = am.guess_app_name
    assert g("Obsidian-1.7.7.AppImage") == "Obsidian"
    assert g("firefox-130.0-1-x86_64.pkg.tar.zst") == "firefox"
    assert g("google-chrome-stable_current_amd64.deb") == "google-chrome-stable"
    assert g("7zip.deb") == "7zip" and g("Foo_Bar_v2.rpm") == "Foo-Bar"


def test_downloads_and_appimage_install(am, tmp_path, monkeypatch):
    monkeypatch.setattr(am.shutil, "which", lambda name: None)
    dl = tmp_path / "dl"
    dl.mkdir()
    (dl / "Obsidian-1.7.7.AppImage").write_bytes(b"\x7fELF" + b"0" * 100)
    (dl / "junk.txt").write_text("x")
    (dl / "d-1.0.deb").write_bytes(b"x")
    names = sorted(r["name"] for r in am.scan_downloads(dl))
    assert names == ["Obsidian-1.7.7.AppImage", "d-1.0.deb"]
    assert am.sha256_of(str(dl / "junk.txt")) == "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"
    assert am.file_origin(str(dl / "junk.txt")) == ""

    apps, desk = tmp_path / "apps", tmp_path / "desk"
    dest, entry = am.install_appimage(dl / "Obsidian-1.7.7.AppImage", apps, desk)
    assert dest.exists() and os.access(dest, os.X_OK) and not (dl / "Obsidian-1.7.7.AppImage").exists()
    text = entry.read_text()
    assert "Name=Obsidian" in text and f'Exec="{dest}" %U' in text and f"X-AppManager-AppImage={dest}" in text
    assert am.read_appimage_entry(entry) == {"name": "Obsidian", "path": str(dest)}
    rows = am.load_appimages(desk)
    assert len(rows) == 1 and rows[0]["source"] == "appimage" and rows[0]["desktop"] == str(entry)

    (dl / "Obsidian-2.0.AppImage").write_bytes(b"\x7fELF")
    for bad in ("Obsidian-2.0.AppImage", "missing.AppImage"):
        try:
            am.install_appimage(dl / bad, apps, desk)
        except RuntimeError:
            pass
        else:
            raise AssertionError("should have refused " + bad)
    (desk / "appimage-other.desktop").write_text("[Desktop Entry]\nName=Not ours\n")
    assert len(am.load_appimages(desk)) == 1               # entries without our marker are ignored


def test_inspect_file(am, tmp_path, monkeypatch):
    pkg = tmp_path / "p-1-1-x86_64.pkg.tar.zst"
    pkg.write_bytes(b"x")
    qip = "Name : foo\nVersion : 1.0-1\nDescription : A foo\nInstalled Size : 1.00 MiB\nPackager : Bob\nInstall Script : Yes\n"
    monkeypatch.setattr(am, "run", lambda cmd, **kw: Result(qip))
    text = " | ".join(t for t, _ in am.inspect_file(str(pkg), "pacman"))
    assert "Package: foo 1.0-1" in text and "runs a script as root" in text
    assert "No signature file" in text and "SHA-256:" in text and "source unknown" in text
    (tmp_path / (pkg.name + ".sig")).write_bytes(b"s")
    assert "(.sig) is next to it" in " | ".join(t for t, _ in am.inspect_file(str(pkg), "pacman"))

    ref = tmp_path / "x.flatpakref"
    ref.write_text("[Flatpak Ref]\nTitle=Foo App\nName=org.foo.App\nBranch=stable\nUrl=https://dl.foo.org/repo/\n")
    assert "Foo App (org.foo.App)" in am.inspect_file(str(ref), "flatpakref")[0][0]
    junk = tmp_path / "junk.txt"
    junk.write_text("x")
    assert any("valid .flatpakref" in t for t, _ in am.inspect_file(str(junk), "flatpakref"))
    assert any("real AppImage" in t for t, _ in am.inspect_file(str(junk), "appimage"))
    deb = tmp_path / "d-1.0.deb"
    deb.write_bytes(b"x")
    assert any("Look for a Flathub" in t for t, _ in am.inspect_file(str(deb), "deb"))
    assert any("Wine" in t for t, _ in am.inspect_file(str(junk), "windows"))


def test_self_install_and_uninstall(am, tmp_path, monkeypatch):
    monkeypatch.setattr(am, "remove_old_install", lambda: None)
    monkeypatch.setattr(am, "INSTALL_DIR", tmp_path / "share/ark-manager")
    monkeypatch.setattr(am, "BIN_PATH", tmp_path / "bin/ark-manager")
    monkeypatch.setattr(am, "DESKTOP_PATH", tmp_path / "apps/ark-manager.desktop")
    monkeypatch.setattr(am.shutil, "which", lambda name: None)
    am.install_self()
    assert (am.INSTALL_DIR / "ark.py").exists()
    assert os.access(am.BIN_PATH, os.X_OK) and "Exec=" in am.DESKTOP_PATH.read_text()
    am.uninstall_self()
    assert not am.BIN_PATH.exists() and not am.DESKTOP_PATH.exists() and not am.INSTALL_DIR.exists()


def test_main_category(am):
    c = am.main_category
    assert c("Network;InstantMessaging;Chat;") == "Internet"
    assert c("Network;FileTransfer;Game;") == "Games"               # games win over everything
    assert c("AudioVideo;Player;Video;") == "Media"
    assert c("Graphics;3DGraphics;") == "Graphics"
    assert c("Development;IDE;") == "Development"
    assert c("System;TerminalEmulator;") == "System & Utilities"
    assert c("") == "Other" and c("Foo;Bar") == "Other"
    assert set(am.CATEGORY_ORDER) >= {name for name, _ in am.CATEGORY_RULES} and am.CATEGORY_ORDER[-1] == "Other"


def test_pacman_app_info_prefers_the_informative_category(am, monkeypatch, tmp_path):
    a = tmp_path / "a.desktop"
    a.write_text("[Desktop Entry]\nType=Application\nName=Foo\n")
    b = tmp_path / "b.desktop"
    b.write_text("[Desktop Entry]\nType=Application\nName=Foo Editor\nCategories=Development;\n")
    monkeypatch.setattr(am.glob, "glob", lambda pattern: [str(a), str(b)])
    monkeypatch.setattr(am, "run", lambda cmd, **kw: Result(f"{a} is owned by foo 1-1\n{b} is owned by foo 1-1\n"))
    assert am.pacman_app_info()["foo"] == {"name": "Foo", "category": "Development", "desktop_file": str(a)}


def test_launch_command(am, monkeypatch):
    monkeypatch.setattr(am.shutil, "which", lambda name: "/usr/bin/" + name)
    assert am.launch_command({"source": "flatpak", "id": "org.example.App"}) == ["flatpak", "run", "org.example.App"]
    assert am.launch_command({"source": "appimage", "id": "/home/u/Applications/X.AppImage"}) == ["/home/u/Applications/X.AppImage"]
    pacman = {"source": "pacman", "id": "firefox", "desktop_file": "/usr/share/applications/firefox.desktop"}
    assert am.launch_command(pacman) == ["gio", "launch", "/usr/share/applications/firefox.desktop"]
    monkeypatch.setattr(am.shutil, "which", lambda name: "/usr/bin/gtk-launch" if name == "gtk-launch" else None)
    assert am.launch_command(pacman) == ["gtk-launch", "firefox.desktop"]
    assert am.launch_command({"source": "pacman", "id": "libfoo", "desktop_file": ""}) is None


def test_session_sees_flatpak_app_folders(am, monkeypatch, tmp_path):
    monkeypatch.setattr(am.shutil, "which", lambda name: "/usr/bin/" + name)
    present = tmp_path / "exports"
    present.mkdir()
    monkeypatch.setattr(am, "FLATPAK_EXPORT_DIRS", (present, tmp_path / "missing"))
    assert not am.session_has_flatpak_dirs({"XDG_DATA_DIRS": "/usr/share"})
    assert am.session_has_flatpak_dirs({"XDG_DATA_DIRS": f"/usr/share:{present}"})
    assert not am.session_has_flatpak_dirs({})                      # the default folders don't include it
    monkeypatch.setattr(am, "FLATPAK_EXPORT_DIRS", (tmp_path / "nothing-here",))
    assert am.session_has_flatpak_dirs({})                          # no Flatpak folders exist: nothing to warn about
    monkeypatch.setattr(am.shutil, "which", lambda name: None)
    assert am.session_has_flatpak_dirs({})                          # Flatpak isn't installed


def test_old_app_manager_install_is_replaced(am, monkeypatch, tmp_path):
    old = tmp_path / "config" / "app-manager"
    old.mkdir(parents=True)
    (old / "config.json").write_text('{"include_aur": true}')
    command = tmp_path / ".local/bin/app-manager"
    command.parent.mkdir(parents=True)
    command.write_text("old")
    monkeypatch.setattr(am, "CONFIG_DIR", tmp_path / "config" / "ark-manager")
    monkeypatch.setattr(am, "CONFIG_PATH", am.CONFIG_DIR / "config.json")
    am.remove_old_install(tmp_path)
    assert am.CONFIG_PATH.read_text() == '{"include_aur": true}' and not command.exists()


def test_parse_appstream_keeps_apps_and_skips_translations(am):
    import io
    xml = b"""<components><component type="desktop-application"><id>org.x.App.desktop</id>
    <name xml:lang="de">Falsch</name><name>Right</name><summary>Does things</summary>
    <categories><category>Network</category></categories>
    <bundle type="flatpak">app/org.x.App/x86_64/stable</bundle></component>
    <component type="addon"><id>a</id><name>Addon</name></component></components>"""
    apps = am.parse_appstream(io.BytesIO(xml), "flatpak")
    assert [(a["id"], a["name"], a["category"], a["key"]) for a in apps] == [
        ("org.x.App", "Right", "Internet", "org.x.app")]


def test_icons_are_found_including_svg_and_other_themes(am, monkeypatch, tmp_path):
    monkeypatch.setattr(am, "ICON_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(am, "PIXMAP_DIR", str(tmp_path / "pixmaps"))
    for rel in ("hicolor/scalable/apps/calc.svg", "breeze/apps/48/files.svg", "pixmaps/term.png"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    assert am.find_icon_file("calc").endswith("calc.svg")
    assert am.find_icon_file("files").endswith("files.svg")
    assert am.find_icon_file("term").endswith("term.png")
    assert am.find_icon_file("nothing") == ""

def test_check_updates_reads_both_sources(am, monkeypatch):
    out = {"checkupdates": Out("vlc 1-1 -> 2-1\n", 0), "flatpak": Out("org.x.App\t3.0\n", 0)}
    monkeypatch.setattr(am.shutil, "which", lambda n: n)
    monkeypatch.setattr(am, "run", lambda cmd, **kw: out[cmd[0]])
    assert [u["id"] for u in am.check_updates()["updates"]] == ["vlc", "org.x.App"]
    out["checkupdates"], out["flatpak"] = Out("", 2), Out("", 0)
    assert am.check_updates()["updates"] == [] and am.check_updates()["errors"] == []
    out["checkupdates"] = Out("", 1)
    assert am.check_updates()["errors"]


class Out:
    def __init__(self, stdout, rc):
        self.stdout, self.returncode, self.stderr = stdout, rc, ""


def test_optional_users_ignores_packages_also_removed(am, monkeypatch):
    text = "Name : lib\nOptional For : other app\n\nName : app\nOptional For : None\n"
    monkeypatch.setattr(am, "run", lambda cmd, **kw: Out(text, 0))
    assert am.optional_users(["lib", "app"]) == ["⚠ lib is optional for: other. It may lose a feature."]


def test_app_details_reads_one_app(am):
    import io
    xml = (b'<components><component><pkgname>x</pkgname><description><p>Hello</p><ul><li>One</li></ul></description>'
           b'<screenshots><screenshot><image width="624">https://h/a.png</image></screenshot></screenshots></component></components>')
    info = am.app_details(io.BytesIO(xml), "repo", "x")
    assert info["text"] == "Hello\n\n\u2022 One" and info["shots"] == ["https://h/a.png"]
