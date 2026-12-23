"""Test helpers. The tests never need a display, pacman, flatpak or a real disk: every outside
command is replaced by canned output."""
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SOURCE = Path(__file__).resolve().parent.parent / "app_manager.py"


class Result:
    """Stands in for subprocess.CompletedProcess."""

    def __init__(self, out="", rc=0, err=""):
        self.stdout, self.returncode, self.stderr = out, rc, err


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, SOURCE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def am(monkeypatch):
    """The module imported without Tk, so the pure logic runs on any machine."""
    monkeypatch.setitem(sys.modules, "tkinter", None)
    return load_module("app_manager_nogui")


class Widget:
    """A do-nothing stand-in for any Tk widget."""

    def __init__(self, *args, **kwargs):
        pass

    def winfo_width(self):
        return 100

    def winfo_height(self):
        return 100

    def winfo_reqheight(self):
        return 50

    def set(self, *args):
        pass

    def __getattr__(self, name):
        return MagicMock()


class Var:
    def __init__(self, value="", **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value

    def trace_add(self, *args):
        pass


class SyncThread:
    """Runs the target immediately, so background work finishes before the test continues."""

    def __init__(self, target=None, daemon=None, args=(), **kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.fixture
def gui(monkeypatch):
    """The module imported with a fake Tk, plus a running App whose threads run inline."""
    tkmod = types.ModuleType("tkinter")
    for name in ("Tk", "Toplevel", "Text", "Label", "Frame", "Canvas"):
        setattr(tkmod, name, Widget)
    tkmod.StringVar = tkmod.BooleanVar = Var
    tkmod.TclError = Exception
    ttkmod = types.ModuleType("tkinter.ttk")
    for name in ("Frame", "Button", "Entry", "Combobox", "Checkbutton", "Label", "Treeview",
                 "Scrollbar", "Style"):
        setattr(ttkmod, name, Widget)
    mbmod = types.ModuleType("tkinter.messagebox")
    for name in ("showinfo", "showerror", "showwarning", "askyesno"):
        setattr(mbmod, name, MagicMock(return_value=True))
    tkmod.ttk, tkmod.messagebox, tkmod.filedialog = ttkmod, mbmod, MagicMock()
    monkeypatch.setitem(sys.modules, "tkinter", tkmod)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", ttkmod)
    monkeypatch.setitem(sys.modules, "tkinter.messagebox", mbmod)
    mod = load_module("app_manager_gui")
    monkeypatch.setattr(mod, "run", lambda cmd, **kw: Result("", 1))
    monkeypatch.setattr(mod, "load_drives", lambda: [])
    monkeypatch.setattr(mod, "scan_reclaimable", lambda: [])
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    monkeypatch.setattr(mod.threading, "Thread", SyncThread)
    monkeypatch.setattr(mod, "load_config", lambda: {})
    monkeypatch.setattr(mod, "save_config", lambda cfg: None)
    app = mod.App()
    app.executed, app.plans = [], []

    def fake_execute(user, root, aur, title, plan=None):
        app.executed.append((user, root, aur, title))
        app.plans.append(plan)

    app.execute = fake_execute
    return mod, app