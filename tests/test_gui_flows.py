"""Tests for what the window does when you click things (with a fake Tk)."""
from pathlib import Path

def make_results():
    return {
        "0|repo|spotifyd": {"source": "repo", "id": "spotifyd", "name": "spotifyd", "label": "Official · extra",
                            "installed": False, "trust": "x", "desc": "", "tag": "repo", "stale": False},
        "1|flatpak|com.spotify.Client": {"source": "flatpak", "id": "com.spotify.Client", "name": "Spotify",
                                         "label": "Flathub", "remote": "flathub", "installed": False,
                                         "trust": "x", "desc": "", "tag": "flatpak", "stale": False},
        "2|aur|spotify": {"source": "aur", "id": "spotify", "name": "spotify", "label": "AUR",
                          "installed": False, "trust": "★ 1", "desc": "", "tag": "aur", "stale": False,
                          "pkgbase": "spotify"},
    }

def test_install_builds_the_right_commands(gui, monkeypatch):
    mod, app = gui
    captured = {}

    class Dialog:
        def __init__(self, parent, text, needs_root, pkexec, aur, view_cb, **kw):
            captured.update(text=text, aur=aur)
            self.result = {"pkexec": True}

    monkeypatch.setattr(mod, "InstallDialog", Dialog)
    monkeypatch.setattr(mod, "preview_repo_install",
                        lambda names: (True, [(n, "1.0", 1000) for n in names] + [("dep1", "1", 2000)], ""))
    monkeypatch.setattr(mod, "flatpak_remote_scope", lambda remote: ("--user", False))
    monkeypatch.setattr(mod, "aur_helper", lambda: "paru")
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/" + name)
    app.wait_window = lambda dlg: None
    app.results = make_results()
    app.gtree.selection = lambda: list(app.results)
    app.install_selected()
    user, root, aur, use_pkexec, title = app.executed[-1]
    assert root == [["pacman", "-S", "--needed", "--noconfirm", "--", "spotifyd"]]
    assert user == [["flatpak", "install", "--user", "-y", "--noninteractive", "flathub", "com.spotify.Client"]]
    assert aur == [["paru", "-S", "--needed", "--", "spotify"]]
    assert "dep1" in captured["text"] and "Download:" in captured["text"]

    monkeypatch.setattr(mod, "aur_helper", lambda: None)            # no helper -> AUR installs refused
    before = len(app.executed)
    app.install_selected()
    assert len(app.executed) == before

def test_cleanup_commands_and_safety(gui, monkeypatch, tmp_path):
    mod, app = gui
    monkeypatch.setattr(mod, "TRASH_DIR", tmp_path / "Trash")
    (mod.TRASH_DIR / "files").mkdir(parents=True)
    (mod.TRASH_DIR / "info").mkdir()
    monkeypatch.setattr(mod, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/" + name)
    app.cfg["use_pkexec"] = True
    items = {i["id"]: i for i in [
        {"id": "pkgcache", "label": "Package cache", "size": 3 << 30, "action": "Clean", "safe": True},
        {"id": "orphans", "label": "Unused packages (2)", "size": 400 << 20, "action": "Review",
         "safe": False, "names": ["liba", "libb"]},
        {"id": "journal", "label": "System logs", "size": 1 << 30, "action": "Clean", "safe": True},
        {"id": "trash", "label": "Trash", "size": 5, "action": "Empty", "safe": True},
        {"id": "flatpak", "label": "Flatpak", "size": None, "action": "Clean", "safe": True}]}
    app.reclaim_action(items["pkgcache"])
    assert app.executed[-1][1] == [["paccache", "-rk2"]] and app.executed[-1][3] is True
    app.reclaim_action(items["journal"])
    assert app.executed[-1][1] == [["journalctl", "--vacuum-size=200M"]]
    app.reclaim_action(items["trash"])
    assert app.executed[-1][0] == [["find", str(mod.TRASH_DIR / "files"), "-mindepth", "1", "-delete"],
                                   ["find", str(mod.TRASH_DIR / "info"), "-mindepth", "1", "-delete"]]
    app.reclaim = list(items.values())
    app.clean_safe()                                   # never touches the "review" items
    user, root, _aur, _pk, _title = app.executed[-1]
    assert ["paccache", "-rk2"] in root and ["journalctl", "--vacuum-size=200M"] in root
    assert not any("liba" in str(c) for c in user + root)
    app._delete_cache(["mozilla", "../etc", "chromium"])
    assert app.executed[-1][0] == [["rm", "-rf", "--", str(mod.CACHE_DIR / "mozilla")],
                                   ["rm", "-rf", "--", str(mod.CACHE_DIR / "chromium")]]

def test_usb_actions_and_system_mount_protection(gui, monkeypatch):
    mod, app = gui
    steps = []
    monkeypatch.setattr(mod, "udisks", lambda args: steps.append(args) or (0, ""))
    usb = {"path": "/dev/sdb", "model": "Ultra", "removable": True, "partitions": [
        {"path": "/dev/sdb1", "name": "sdb1", "mounts": ["/run/media/me/USB"]}]}
    internal = {"path": "/dev/nvme0n1", "model": "SSD", "removable": False, "partitions": []}
    app.eject(usb)
    assert steps == [["unmount", "-b", "/dev/sdb1"], ["power-off", "-b", "/dev/sdb"]]
    steps.clear()
    app.eject(internal)                                          # internal disks are never ejected
    app.unmount({"path": "/dev/nvme0n1p2", "name": "p2", "mounts": ["/"]})   # nor system mounts
    assert steps == []
    app.mount({"path": "/dev/sdb1", "name": "sdb1"})
    assert steps[-1] == ["mount", "-b", "/dev/sdb1"]

def test_appimages_in_installed_tab_and_removal(gui, tmp_path):
    mod, app = gui
    row = {"source": "appimage", "id": str(tmp_path / "X.AppImage"), "desktop": str(tmp_path / "x.desktop"),
           "installation": "", "name": "X", "is_app": True, "version": "", "size": 5, "date": "",
           "reason": "", "desc": "AppImage", "required_by": "None"}
    app.rows = [row]
    app.view.set("All packages")
    app.source.set("AppImage")
    assert app.visible_rows() == [row]
    app.source.set("Flatpak")
    assert app.visible_rows() == []
    shown = []

    class Dialog:
        def __init__(self, parent, text, *a, **k):
            shown.append(text)
            self.result = {"delete_data": False, "unused": False, "pkexec": False}

    mod.ConfirmDialog = Dialog
    app.wait_window = lambda dlg: None
    app.confirm_and_remove([], [], [row])
    assert app.executed[-1][0] == [["rm", "-f", "--", row["id"], row["desktop"]]]
    assert app.executed[-1][1] == [] and "AppImages" in shown[-1]

def test_from_file_tab(gui, monkeypatch, tmp_path):
    mod, app = gui
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/" + name)
    dialogs = []

    class Dialog:
        def __init__(self, parent, text, needs_root, pkexec, aur, view_cb, warn=None, ack_text=None):
            dialogs.append((needs_root, ack_text))
            self.result = {"pkexec": True}

    monkeypatch.setattr(mod, "InstallDialog", Dialog)
    app.wait_window = lambda dlg: None
    app.cfg["use_pkexec"] = True
    rows = {
        "pkg": {"path": str(tmp_path / "p.pkg.tar.zst"), "name": "p.pkg.tar.zst", "kind": "pacman", "size": 1, "mtime": 0},
        "ref": {"path": str(tmp_path / "x.flatpakref"), "name": "x.flatpakref", "kind": "flatpakref", "size": 1, "mtime": 0},
        "bun": {"path": "/x/a.flatpak", "name": "a.flatpak", "kind": "flatpak", "size": 1, "mtime": 0},
        "deb": {"path": str(tmp_path / "discord-1.0.deb"), "name": "discord-1.0.deb", "kind": "deb", "size": 1, "mtime": 0},
        "app": {"path": str(tmp_path / "Obsidian-2.0.AppImage"), "name": "Obsidian-2.0.AppImage", "kind": "appimage", "size": 1, "mtime": 0}}
    app.file_rows = {r["path"]: r for r in rows.values()}

    def pick(key):
        app.ftree.selection = lambda: [rows[key]["path"]]

    pick("pkg")
    app.install_file()
    assert app.executed[-1][1] == [["pacman", "-U", "--noconfirm", "--", rows["pkg"]["path"]]]
    assert dialogs[-1] == (True, "I trust where this file came from")      # always asks for an acknowledgement
    pick("ref")
    app.install_file()
    assert app.executed[-1][0] == [["flatpak", "install", "--user", "-y", "--noninteractive", "--from", rows["ref"]["path"]]]
    pick("bun")
    app.install_file()
    assert app.executed[-1][0][0][-2:] == ["--bundle", "/x/a.flatpak"]

    count = len(app.executed)
    pick("deb")
    app.install_file()
    assert len(app.executed) == count                                      # .deb is never installed directly
    searches = []
    app.do_search = lambda: searches.append(app.q.get())
    app.find_alternative()
    assert searches == ["discord"] and app.mode == "get"

    installed = []
    monkeypatch.setattr(mod, "install_appimage",
                        lambda path: installed.append(path) or (Path("/home/u/Applications/O.AppImage"), Path("/d")))
    pick("app")
    app.install_file()
    assert installed == [rows["app"]["path"]] and len(app.executed) == count   # done in Python, not via execute

def test_storage_and_results_render_without_errors(gui):
    mod, app = gui
    drives = mod.parse_lsblk({"blockdevices": [
        {"name": "sdb", "path": "/dev/sdb", "model": "Ultra", "size": 32000000000, "type": "disk",
         "rm": True, "tran": "usb", "children": [
             {"name": "sdb1", "path": "/dev/sdb1", "size": 1, "type": "part", "fstype": "exfat",
              "mountpoints": ["/run/media/x"], "fsused": 1, "fssize": 2}]}]})
    app._drives_in(drives)
    app.expanded.add("/dev/sdb")
    app.render_drives()
    app.health["/dev/sdb"] = "checking"
    app.render_drives()
    app.reclaim = [{"id": "trash", "label": "Trash", "size": 0, "action": "Empty", "safe": True}]
    app.render_reclaim()
    assert app._safe_items() == []                      # nothing to clean -> the green button is disabled
    for mode in ("storage", "get", "file", "installed"):
        app.set_mode(mode)
