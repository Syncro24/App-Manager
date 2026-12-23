"""Live progress parsing, the pseudo-terminal runner, and the job window."""

PACMAN = (
    ":: Retrieving packages...\n"
    " firefox-130.0-1-x86_64                70.0 MiB  18.2 MiB/s 00:04 [######################] 100%\n"
    " gtk3-3.24.43-1-x86_64                  5.0 MiB  12.0 MiB/s 00:00 [######################] 100%\n"
    " Total (2/2)                           75.0 MiB  19.0 MiB/s 00:04 [######################] 100%\n"
    "(1/4) checking keys in keyring                     [######################] 100%\n"
    ":: Processing package changes...\n"
    "(1/2) installing gtk3                              [######################] 100%\n"
    "(2/2) installing firefox                           [######################] 100%\n")

PLAN = [{"name": "firefox", "key": "firefox-130.0-1", "size": 70 * 1024 ** 2},
        {"name": "gtk3", "key": "gtk3-3.24.43-1", "size": 5 * 1024 ** 2}]


def run_events(am, text, chunk=7):
    parser = am.ProgressParser()
    events = []
    for i in range(0, len(text), chunk):             # arbitrary chunk sizes, even mid-line
        events += parser.feed(text[i:i + chunk])
    return events


def test_pacman_lines_become_events(am):
    kinds = [e["kind"] for e in run_events(am, PACMAN)]
    assert kinds == ["stage", "file", "file", "total", "phase", "stage", "phase", "phase"]
    first = [e for e in run_events(am, PACMAN) if e["kind"] == "file"][0]
    assert first["name"] == "firefox-130.0-1-x86_64" and first["pct"] == 100 and first["speed"] == "18.2 MiB/s"


def test_redrawn_progress_lines_and_colours(am):
    text = ("\x1b[1m firefox-130.0-1-x86_64   70.0 MiB  1.0 MiB/s 01:10 [#-------] 10%\x1b[0m\r"
            " firefox-130.0-1-x86_64   70.0 MiB  9.0 MiB/s 00:07 [#####---] 50%\r"
            " firefox-130.0-1-x86_64   70.0 MiB  9.5 MiB/s 00:00 [########] 100%\n")
    assert [e["pct"] for e in run_events(am, text)] == [10, 50, 100]


def test_model_tracks_every_file_and_the_overall_bar(am):
    model = am.ProgressModel(PLAN)
    assert [i["state"] for i in model.items] == ["Waiting", "Waiting"]
    events = run_events(am, ":: Retrieving packages...\n firefox-130.0-1-x86_64    70.0 MiB  18.2 MiB/s 00:04 [####----] 50%\n")
    for ev in events:
        model.apply(ev)
    firefox, gtk = model.items
    assert (firefox["state"], gtk["state"]) == ("50%", "Waiting")
    assert model.phase == "Downloading…" and model.speed == "18.2 MiB/s"
    assert abs(model.overall - 0.5 * 70 / 75) < 0.01           # weighted by file size
    for ev in run_events(am, PACMAN):
        model.apply(ev)
    assert [i["state"] for i in model.items] == ["Done ✓", "Done ✓"]
    assert model.phase.startswith("Installing 2 of 2")
    model.finish(True)
    assert model.overall == 1.0 and model.phase == "Done"


def test_model_adds_files_it_didnt_know_about(am):
    model = am.ProgressModel()
    for ev in run_events(am, " extra-thing-1.0-1-any    1.0 MiB  1.0 MiB/s 00:01 [####] 100%\n"):
        model.apply(ev)
    assert [i["name"] for i in model.items] == ["extra-thing-1.0-1-any"] and model.items[0]["pct"] == 100


def test_flatpak_progress(am):
    text = (" 1.     org.freedesktop.Platform.GL.default        23.08   i  flathub  < 150.5 MB\n"
            " 2.     org.example.App                            stable  i  flathub  < 500.0 MB\n"
            "Installing 1/2… ████████████████████ 100%  12.5 MB/s\n"
            "Installing 2/2… ██████████░░░░░░░░░░ 50%  9.1 MB/s\n")
    model = am.ProgressModel()
    for ev in run_events(am, text):
        model.apply(ev)
    assert [i["name"] for i in model.items] == ["org.freedesktop.Platform.GL.default", "org.example.App"]
    assert [i["state"] for i in model.items] == ["Done ✓", "50%"]
    assert abs(model.overall - 0.75) < 0.001 and model.phase == "Installing 2 of 2…"


def test_unrelated_output_is_ignored(am):
    assert run_events(am, "resolving dependencies...\nlooking for conflicting packages...\n(1) not a phase\n") == []
    assert am.bar_text(50, 10) == "█████░░░░░" and am.bar_text(0, 4) == "░░░░" and am.bar_text(100, 4) == "████"


def test_root_script_runs_everything_but_asks_once(am):
    script = am.root_script([["paccache", "-rk2"], ["journalctl", "--vacuum-size=200M"]])
    assert script.startswith("rc=0; echo ") and script.endswith('exit "$rc"')
    assert "paccache -rk2 || rc=$?" in script and "journalctl --vacuum-size=200M || rc=$?" in script


def test_wants_progress(am):
    assert am.wants_progress([], [["pacman", "-S", "--needed", "x"]], [], None)
    assert am.wants_progress([["flatpak", "install", "--user", "x"]], [], [], None)
    assert am.wants_progress([], [], [["paru", "-S", "x"]], None)
    assert am.wants_progress([], [], [], [{"name": "x"}])
    assert not am.wants_progress([["rm", "-rf", "x"]], [["pacman", "-Rns", "x"]], [], None)


def test_streaming_uses_a_terminal_and_accepts_typed_answers(am):
    out, sent = [], []

    def on_start(send):
        sent.append(send)

    def on_text(chunk):
        out.append(chunk)
        if "Name?" in "".join(out) and sent and sent[0] and not getattr(on_text, "answered", False):
            on_text.answered = True
            sent[0]("ran\n")

    code = ("import sys\nprint(sys.stdout.isatty())\nname = input('Name? ')\nprint('hello ' + name)\n"
            "open('/dev/tty', 'w').write('has-controlling-terminal\\n')")
    rc = am.run_streaming(["python3", "-c", code], on_text, on_start)
    text = "".join(out)
    assert rc == 0, text
    assert "True" in text and "hello ran" in text and "has-controlling-terminal" in text
    assert sent[-1] is None                                  # told the input line the program ended


def test_streaming_reports_missing_programs(am):
    out = []
    assert am.run_streaming(["definitely-not-a-program-xyz"], out.append) == 1
    assert out and "No such file" in out[0]


def test_streaming_returns_the_exit_code(am):
    assert am.run_streaming(["python3", "-c", "import sys; sys.exit(3)"], lambda s: None) == 3


def test_job_panel_shows_progress_and_asks_for_passwords(gui):
    mod, app = gui
    win = mod.JobPanel(app, "Installing…", plan=PLAN, track=True)
    win.write(PACMAN.split("(1/4)")[0])
    win._tick()
    assert [i["state"] for i in win.model.items] == ["Done ✓", "Done ✓"] and win.model.overall == 1.0
    win.write("\n[sudo] password for ran: ")
    assert win.mask_var.get() is True and win._cur == "[sudo] password for ran: "
    sent = []
    win.set_sender(sent.append)
    win.input_var.set("secret")
    win._send_entry()
    assert sent == ["secret\n"] and win.mask_var.get() is False and win.input_var.get() == ""
    win.write("\nProceed with installation? [Y/n] ")
    assert win.mask_var.get() is False and "question" in win.hint_var.get()
    win._send_raw("\x03")                                    # Cancel types Ctrl+C into the program
    assert sent[-1] == "\x03"
    win.write("abc\rxyz")
    assert win._cur == "xyz"                                  # a carriage return rewrites the line
    win.finish(True)
    assert win.model.phase == "Done"


def test_execute_runs_inside_the_app_and_never_opens_a_terminal(gui, monkeypatch):
    mod, app = gui
    opened, ran = [], []

    class Window:
        def __init__(self, parent, title, plan=None, track=False, removing=False):
            opened.append((title, track, plan))
            self.running, self.retry = True, None

        def pack(self, **kw):
            pass

        def destroy(self):
            pass

        def write(self, s):
            pass

        def set_sender(self, send):
            pass

        def finish(self, ok, terminal=False):
            self.running = False
            ran.append(("finished", ok))

    monkeypatch.setattr(mod, "JobPanel", Window)
    monkeypatch.setattr(mod, "run_streaming", lambda cmd, on_text, on_start=None: ran.append(cmd) or 0)
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("terminal!")))
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(mod, "session_has_flatpak_dirs", lambda env=None: True)
    for name in ("reload", "refresh_storage", "refresh_downloads"):
        monkeypatch.setattr(app, name, lambda: None)
    run = mod.App.execute.__get__(app)
    root = [["pacman", "-S", "--needed", "--noconfirm", "--", "foo"], ["paccache", "-rk2"]]

    run([["find", "/x", "-delete"]], root, [["paru", "-S", "--", "bar"]], "Installing…", plan=[{"name": "foo"}])
    drain(app)
    script = [c for c in ran if isinstance(c, list) and c[0] == "pkexec"][0]
    assert script[:4] == ["pkexec", "--disable-internal-agent", "bash", "-c"] and "pacman -S --needed --noconfirm -- foo" in script[4]
    assert ran[0] == ["find", "/x", "-delete"] and ran[2] == ["paru", "-S", "--", "bar"]
    assert opened[-1][1] is True and ("finished", True) in ran

    ran.clear()
    run([], root, [], "Installing…")                          # always the popup, never sudo
    drain(app)
    assert [c for c in ran if isinstance(c, list)][0][0] == "pkexec"

    run([["rm", "-f", "x"]], [], [], "Cleaning…")      # nothing to download: plain output view
    drain(app)
    assert opened[-1][1] is False


def drain(app):
    while not app.jobs.empty():
        app.jobs.get_nowait()()


def test_removal_progress_marks_each_package(am):
    plan = [{"name": n, "key": n, "size": 0} for n in ("tree", "libtree")]
    model = am.ProgressModel(plan, removing=True)
    for ev in run_events(am, "(1/2) removing tree                [######] 100%\n"):
        model.apply(ev)
    assert [i["state"] for i in model.items] == ["Removed ✓", "Waiting"] and model.overall == 0.5
    model.finish(False)
    assert model.items[1]["state"] == "Not removed"
