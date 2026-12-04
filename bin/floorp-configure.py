#!/usr/bin/env python3
"""Prepare Floorp's native X Web App without editing a running prefs.js."""
import fcntl
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import time

import importlib.util

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("panel_browser", Path(__file__).with_name("panel-browser.py"))
browser = importlib.util.module_from_spec(spec)
spec.loader.exec_module(browser)


def register(profile, app_id):
    profile_path = Path(profile)
    if profile_path.is_symlink() or not profile_path.is_dir():
        raise ValueError("Unsafe Floorp profile directory")
    if os.lstat(profile_path).st_uid != os.getuid():
        raise ValueError("Unsafe Floorp profile directory")
    directory = profile_path / "ssb"
    if directory.is_symlink():
        raise ValueError("Unsafe Floorp app directory")
    directory.mkdir(mode=0o700, exist_ok=True)
    dir_info = os.lstat(directory)
    if not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != os.getuid():
        raise ValueError("Unsafe Floorp app directory")
    directory.chmod(0o700)
    path = directory / "ssb.json"
    if path.is_symlink():
        raise ValueError("Unsafe Floorp app registry")
    if path.exists():
        path.chmod(0o600, follow_symlinks=False)
    original = browser.read_text(path) if path.exists() else None
    data = json.loads(original) if original is not None else {}
    if any(app.get("id") == app_id for app in data.values()):
        return
    # This is the native DataStore manifest contract, not a separate profile.
    data["https://x.com/:0"] = {
        "id": app_id, "name": "X", "short_name": "X", "start_url": "https://x.com/",
        "scope": "https://x.com/", "display": "standalone", "userContextId": 0,
        "icon": "https://abs.twimg.com/favicons/twitter.3.ico",
    }
    fd, name = tempfile.mkstemp(dir=directory, prefix=".x-panel-")
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        current = browser.read_text(path) if path.exists() else None
        if current != original:
            raise ValueError("Floorp app registry changed; retry opening the panel")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def hide_toolbar(command, profile):
    import gi
    from gi.repository import Gio, GLib
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    def call(method, parameters):
        return bus.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.freedesktop.DBus.Properties",
                             method, parameters, None, Gio.DBusCallFlags.NONE, 3000, None)
    previous = call("Get", GLib.Variant("(ss)", ("org.a11y.Status", "IsEnabled"))).unpack()[0]
    if not previous:
        call("Set", GLib.Variant("(ssv)", ("org.a11y.Status", "IsEnabled", GLib.Variant("b", True))))
    try:
        _hide_toolbar(command, profile)
    finally:
        if not previous:
            call("Set", GLib.Variant("(ssv)", ("org.a11y.Status", "IsEnabled", GLib.Variant("b", False))))


def profile_pid(profile):
    """Return the PID of the live process holding this Floorp profile's lock."""
    profile_path = Path(profile)
    if profile_path.is_symlink() or not profile_path.is_dir():
        return None
    lock_path = profile_path / ".parentlock"
    try:
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        query = struct.pack("hhqqi", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
        l_type, _, _, _, l_pid = struct.unpack("hhqqi", fcntl.fcntl(fd, fcntl.F_GETLK, query))
        if l_type != fcntl.F_UNLCK and l_pid > 0:
            return l_pid
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def _hide_toolbar(command, profile, *, atspi=None, pid_lookup=profile_pid,
                  popen=subprocess.Popen, sleep=time.sleep, monotonic=time.monotonic):
    # Floorp observes this preference live. Use its own settings control, never
    # overwrite prefs.js or restart the user's browser to apply the change.
    if atspi is None:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi as atspi
    atspi.set_timeout(1000, 1000)

    budget = [0]
    def visit():
        budget[0] += 1
        if budget[0] > 2000:
            raise ValueError("Floorp accessibility tree exceeds budget")

    def tabs(node, depth=0):
        visit()
        if node is None or depth > 6:
            return
        if node.get_role_name() == "document web":
            return
        if node.get_role_name() == "page tab":
            yield node
            return
        for index in range(min(node.get_child_count(), 80)):
            yield from tabs(node.get_child_at_index(index), depth + 1)

    def apps():
        # Scope accessibility inspection strictly to the Floorp process holding
        # the selected profile's lock, never another open Floorp profile.
        pid = pid_lookup(profile)
        if pid is None or pid <= 0:
            return
        desktop = atspi.get_desktop(0)
        for index in range(min(desktop.get_child_count(), 80)):
            app = desktop.get_child_at_index(index)
            if app is not None and app.get_name() == "Floorp" and app.get_process_id() == pid:
                yield app

    launch_cmd = [*browser.without_profile(command), "--profile", profile,
                  "--new-tab", "about:hub#/features/webapps"]
    previous = [tab for app in apps() for tab in tabs(app)]
    popen(launch_cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def controls(node, depth=0):
        visit()
        if node is None or depth > 22:
            return
        name = node.get_name()
        if name == "Show Toolbar" and node.get_role_name() == "toggle button":
            yield node
            return
        # Restrict document inspection to the settings page we just opened.
        if node.get_role_name() == "document web" and name != "Floorp Hub":
            return
        for index in range(min(node.get_child_count(), 80)):
            yield from controls(node.get_child_at_index(index), depth + 1)

    started = monotonic()
    deadline = started + 18
    retried = False
    while monotonic() < deadline:
        budget[0] = 0
        for app in apps():
            for control in controls(app):
                if control.get_state_set().contains(atspi.StateType.CHECKED):
                    if not control.get_action_iface().do_action(0):
                        raise ValueError("Floorp refused the toolbar setting")
                    sleep(0.2)
                    break
                # Close only the settings tab this invocation created.
                for tab in list(tabs(app)):
                    if tab in previous or tab.get_name() != "Floorp Hub":
                        continue
                    for index in range(min(tab.get_child_count(), 80)):
                        close = tab.get_child_at_index(index)
                        if close is not None and "tab-close-button" in close.get_attributes().get("class", "").split():
                            close.get_action_iface().do_action(0)
                            break
                return
        # A first-run browser can create profiles.ini before its remote command
        # listener is ready. Retry once after startup, without spawning a loop.
        if not retried and monotonic() - started > 5:
            popen(launch_cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            retried = True
        sleep(0.2)
    raise ValueError("Floorp Web App toolbar setting could not be verified")


if __name__ == "__main__":
    try:
        raw = sys.stdin.read(262145)
        if len(raw) > 262144:
            raise ValueError("Oversized Floorp configuration input")
        info = json.loads(raw)
        register(info["profile"], info["appId"])
        hide_toolbar(info["baseCommand"], info["profile"])
    except Exception as error:
        print(f"Cannot prepare Floorp X panel: {error}", file=sys.stderr)
        sys.exit(1)
