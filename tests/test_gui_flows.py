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
        def __init__(self, parent, text, needs_root, aur, view_cb, **kw):
            captured.update(text=text, aur=aur)
            self.result = {}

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
    user, root, aur, title = app.executed[-1]
    assert root == [["pacman", "-S", "--needed", "--noconfirm", "--", "spotifyd"]]
    assert user == [["flatpak", "install", "--user", "-y", "--noninteractive", "flathub", "com.spotify.Client"]]
    assert aur == [["paru", "-S", "--needed", "--sudo", "pkexec", "--sudoflags=--disable-internal-agent",
                    "--skipreview", "--", "spotify"]]
    assert app.plans[-1] == [{"name": "spotifyd", "key": "spotifyd-1.0", "size": 1000},
                             {"name": "dep1", "key": "dep1-1", "size": 2000}]   # what the progress view will list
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
    items = {i["id"]: i for i in [
        {"id": "pkgcache", "label": "Package cache", "size": 3 << 30, "action": "Clean", "safe": True},
        {"id": "orphans", "label": "Unused packages (2)", "size": 400 << 20, "action": "Review",
         "safe": False, "names": ["liba", "libb"]},
        {"id": "journal", "label": "System logs", "size": 1 << 30, "action": "Clean", "safe": True},
        {"id": "trash", "label": "Trash", "size": 5, "action": "Empty", "safe": True},
        {"id": "flatpak", "label": "Flatpak", "size": None, "action": "Clean", "safe": True}]}
    app.reclaim_action(items["pkgcache"])
    assert app.executed[-1][1] == [["paccache", "-rk2"]]
    app.reclaim_action(items["journal"])
    assert app.executed[-1][1] == [["journalctl", "--vacuum-size=200M"]]
    app.reclaim_action(items["trash"])
    assert app.executed[-1][0] == [["find", str(mod.TRASH_DIR / "files"), "-mindepth", "1", "-delete"],
                                   ["find", str(mod.TRASH_DIR / "info"), "-mindepth", "1", "-delete"]]
    app.reclaim = list(items.values())
    app.clean_safe()                                   # never touches the "review" items
    user, root, _aur, _title = app.executed[-1]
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
            self.result = {"delete_data": False, "unused": False}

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
        def __init__(self, parent, text, needs_root, aur, view_cb, warn=None, ack_text=None):
            dialogs.append((needs_root, ack_text))
            self.result = {}

    monkeypatch.setattr(mod, "InstallDialog", Dialog)
    app.wait_window = lambda dlg: None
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


def app_row(ident, category, source="pacman", is_app=True):
    return {"source": source, "id": ident, "installation": "", "name": ident, "is_app": is_app,
            "category": category, "desktop_file": "", "version": "", "size": 1, "date": "",
            "reason": "", "desc": "", "required_by": "None"}


def test_category_chips_and_filter(gui):
    mod, app = gui
    app.rows = [app_row("firefox", "Internet"), app_row("discord", "Internet"),
                app_row("vlc", "Media"), app_row("libx", "", is_app=False)]
    app.view.set("Apps")
    app.cat.set("All")
    assert len(app.visible_rows()) == 3
    app.cat.set("Internet")
    assert {r["id"] for r in app.visible_rows()} == {"firefox", "discord"}
    assert len(app.visible_rows(ignore_category=True)) == 3          # chip counts ignore the chosen chip
    app.refresh_table()
    app.cat.set("Games")                                             # no games installed: fall back to All
    app.refresh_table()
    assert app.cat.get() == "All"
    app.view.set("All packages")
    app.cat.set("Internet")
    assert len(app.visible_rows()) == 4                              # categories only apply in the Apps view
    app.refresh_table()
    assert app._chips_shown is False
    app.view.set("Apps")
    app.refresh_table()
    assert app._chips_shown is True


def test_launch_button_and_flatpak_banner(gui, monkeypatch):
    mod, app = gui
    started = []
    monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/" + name)
    row = app_row("org.example.App", "Games", source="flatpak")
    app.by_iid = {"k": row}
    app.tree.selection = lambda: ["k"]
    app.launch_selected()
    assert started == [["flatpak", "run", "org.example.App"]]
    app.tree.selection = lambda: []
    app.launch_selected()
    assert len(started) == 1                                          # nothing selected: nothing starts

    monkeypatch.setattr(mod, "session_has_flatpak_dirs", lambda env=None: False)
    saved = []
    monkeypatch.setattr(mod, "save_config", lambda cfg: saved.append(dict(cfg)))
    app._update_banner()
    assert app._banner_shown                                          # session can't see Flatpak apps: warn
    app._dismiss_banner()
    assert not app._banner_shown and saved[-1]["hide_flatpak_banner"] is True
    monkeypatch.setattr(mod, "session_has_flatpak_dirs", lambda env=None: True)
    app.cfg["hide_flatpak_banner"] = False
    app._update_banner()
    assert not app._banner_shown                                      # nothing to warn about


def test_search_shows_each_source_and_survives_failures(gui, monkeypatch, tmp_path):
    mod, app = gui
    monkeypatch.setattr(mod, "CACHE_DIR", tmp_path)
    calls = []

    def slow(terms):
        calls.append(terms)
        raise mod.subprocess.TimeoutExpired("flatpak", 30)

    monkeypatch.setattr(mod, "search_repos", lambda terms: [])
    monkeypatch.setattr(mod, "search_flathub", slow)
    app.q.set("spotify")
    app.do_search()
    app.do_search()                                   # still pending: not started twice
    assert len(calls) == 1
    app.jobs.put(lambda: 1 / 0)                       # a broken update queued after the results
    later = []
    app.jobs.put(lambda: later.append(True))
    app._poll()
    assert later and app.searching is None
    assert app.raw_search[4] == ["Flathub timed out"] and app.raw_search[6] == []
    assert "ZeroDivisionError" in (tmp_path / "ark-manager" / "error.log").read_text()


def test_removal_preview_uses_flags_pacman_accepts(gui, monkeypatch):
    mod, app = gui
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": "stop here"})()

    monkeypatch.setattr(mod, "run", fake_run)
    app.confirm_and_remove(["tree"], [], [])
    flags = seen[-1][1]
    assert "p" in flags and "n" not in flags          # pacman rejects --nosave with --print


def test_every_execute_call_passes_a_text_title(gui, monkeypatch, tmp_path):
    mod, app = gui
    monkeypatch.setattr(mod, "CACHE_DIR", tmp_path)
    app._delete_cache(["mozilla"])
    assert app.executed[-1][3] == "Cleaning caches…" and app.plans[-1] is None


def test_category_browse(gui, monkeypatch):
    mod, app = gui
    si = "extra firefox 1.0\nextra dillo 3.0\n"
    apps = [{"key": "dillo", "id": "dillo", "source": "repo", "name": "Dillo", "desc": "Small browser",
             "category": "Internet"},
            {"key": "firefox", "id": "firefox", "source": "repo", "name": "Firefox", "desc": "Web browser",
             "category": "Internet"}]
    monkeypatch.setattr(mod, "load_catalog", lambda: (apps, []))
    monkeypatch.setattr(mod, "run", lambda cmd, **kw: type("R", (), {"stdout": si})())
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/" + name)
    app.get_source.set("All sources")
    app.open_category("Internet")
    app._poll()
    assert [r["name"] for r in app.results.values()] == ["Dillo", "Firefox"]
    app.get_source.set("Official repos")
    app.show_results()
    assert [r["id"] for r in app.results.values()] == ["dillo", "firefox"]
    app.filter.set("small")
    app.show_category()
    assert [r["id"] for r in app.results.values()] == ["dillo"]
    app.show_categories()
    assert app.browse is None and app.results == {}
    app.open_category("Internet")
    app.show_categories()
    app._poll()                                   # a late answer must not refill the page
    assert app.results == {}


def test_open_recent_app(gui):
    mod, app = gui
    row = make_results()["0|repo|spotifyd"]
    app.open_app({**row, "version": "1.0"})
    assert [r["id"] for r in app.results.values()] == ["spotifyd"] and app.browse is None


def test_jxl_icons_are_converted_once_then_used(gui, monkeypatch, tmp_path):
    mod, app = gui
    monkeypatch.setattr(mod, "CACHE_DIR", tmp_path / "cache")
    icon = tmp_path / "a.jxl"
    icon.write_text("x")
    converted = []

    def fake_convert(path):
        converted.append(path)
        target = mod.png_cache_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("png")

    monkeypatch.setattr(mod, "to_png", fake_convert)
    loaded = []
    monkeypatch.setattr(mod, "load_icon", lambda p: loaded.append(p) or p)
    app.icon_paths = {("repo", "a"): str(icon)}
    row = {"source": "repo", "id": "a"}
    app.app_icon(row)
    app.convert_icons()
    app.app_icon(row)
    app.convert_icons()
    assert converted == [str(icon)] and loaded[-1].endswith(".png")

def test_update_one_touches_only_that_flatpak(gui):
    mod, app = gui
    app.update_one({"source": "flatpak", "installation": "user", "id": "org.x.App", "name": "X"})
    app.update_one({"source": "pacman", "installation": "", "id": "vim", "name": "Vim"})
    assert [e[:2] for e in app.executed] == [
        ([["flatpak", "update", "--user", "--noninteractive", "org.x.App"]], [])]


def test_orphan_cleanup_never_cascades(gui):
    mod, app = gui
    app.run_uninstall(["libfoo"], [], {"unused": False, "delete_data": False}, cascade=False)
    assert app.executed[-1][1] == [["pacman", "-Rn", "--noconfirm", "--", "libfoo"]]


def test_problem_popup_builds(gui):
    mod, app = gui
    mod.show_problem(app, "What", "Todo", "Detail")
