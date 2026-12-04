import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("floorp_configure", ROOT / "bin/floorp-configure.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeStateSet:
    def __init__(self, states):
        self.states = set(states)

    def contains(self, state):
        return state in self.states


class FakeAction:
    def __init__(self, callback):
        self.callback = callback

    def do_action(self, index):
        self.callback(index)
        return True


class FakeNode:
    def __init__(self, name, role, *, pid=-1, children=None, states=(), attrs=None, on_action=None):
        self.name = name
        self.role = role
        self.pid = pid
        self.children = list(children or [])
        self.states = set(states)
        self.attrs = dict(attrs or {})
        self.on_action = on_action

    def get_name(self):
        return self.name

    def get_role_name(self):
        return self.role

    def get_process_id(self):
        return self.pid

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        return self.children[index]

    def get_state_set(self):
        return FakeStateSet(self.states)

    def get_attributes(self):
        return self.attrs

    def get_action_iface(self):
        return FakeAction(self.on_action)


class FakeAtspi:
    class StateType:
        CHECKED = "checked"

    def __init__(self, apps):
        self.desktop = FakeNode("desktop", "desktop frame", children=apps)

    def set_timeout(self, val, startup):
        pass

    def get_desktop(self, index):
        return self.desktop


def make_floorp_app(pid, *, checked=True, has_hub=True):
    events = {"toggled": 0, "closed": 0}
    toggle = FakeNode("Show Toolbar", "toggle button",
                      states={FakeAtspi.StateType.CHECKED} if checked else set())
    def on_toggle(_):
        events["toggled"] += 1
        toggle.states.discard(FakeAtspi.StateType.CHECKED)
    toggle.on_action = on_toggle

    close_btn = FakeNode("Close", "push button", attrs={"class": "tab-close-button"})
    def on_close(_):
        events["closed"] += 1
    close_btn.on_action = on_close

    children = []
    if has_hub:
        children.append(FakeNode("Floorp Hub", "page tab", children=[close_btn]))
        children.append(FakeNode("Floorp Hub", "document web", children=[toggle]))
    app = FakeNode("Floorp", "application", pid=pid, children=children)
    return app, events


class FloorpConfigureTests(unittest.TestCase):
    def test_profile_pid_reads_live_parentlock_holder(self):
        with tempfile.TemporaryDirectory() as folder:
            lock_path = Path(folder) / ".parentlock"
            child = subprocess.Popen(
                [sys.executable, "-c",
                 "import fcntl, os, struct, sys, time; "
                 "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
                 "fcntl.fcntl(fd, fcntl.F_SETLK, struct.pack('hhqqi', fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)); "
                 "print(os.getpid(), flush=True); time.sleep(5)",
                 str(lock_path)],
                stdout=subprocess.PIPE, text=True,
            )
            try:
                expected = int(child.stdout.readline().strip())
                self.assertEqual(module.profile_pid(folder), expected)
            finally:
                child.stdout.close()
                child.terminate()
                child.wait(timeout=5)
            # After the holder exits, the stale file must not return a PID.
            self.assertIsNone(module.profile_pid(folder))

    def test_profile_pid_rejects_missing_and_symlink_locks(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(module.profile_pid(folder))
            real = Path(folder) / "other"
            real.write_text("")
            (Path(folder) / ".parentlock").symlink_to(real)
            self.assertIsNone(module.profile_pid(folder))

    def test_hide_toolbar_never_touches_another_open_floorp_profile(self):
        other_app, other_events = make_floorp_app(1001, checked=True, has_hub=True)
        target_app, target_events = make_floorp_app(2002, checked=True, has_hub=False)
        atspi = FakeAtspi([other_app, target_app])
        launched = []
        clock = [0.0]

        def fake_popen(cmd, **kwargs):
            launched.append(cmd)
            # Launching opens the Floorp Hub tab only in the target profile.
            new_app, new_events = make_floorp_app(2002, checked=True, has_hub=True)
            target_app.children[:] = new_app.children
            target_events["ref"] = new_events

        def fake_sleep(dt):
            clock[0] += dt

        module._hide_toolbar(
            ["floorp", "-P", "Other", "--no-remote"],
            "/tmp/selected-profile",
            atspi=atspi,
            pid_lookup=lambda _: 2002,
            popen=fake_popen,
            sleep=fake_sleep,
            monotonic=lambda: clock[0],
        )

        self.assertEqual(other_events, {"toggled": 0, "closed": 0})
        self.assertEqual(target_events["ref"], {"toggled": 1, "closed": 1})
        self.assertEqual(launched[0], ["floorp", "--profile", "/tmp/selected-profile",
                                       "--new-tab", "about:hub#/features/webapps"])

    def test_hide_toolbar_waits_for_target_profile_and_fails_closed_if_unowned(self):
        other_app, other_events = make_floorp_app(1001, checked=True, has_hub=True)
        atspi = FakeAtspi([other_app])
        clock = [0.0]

        def fake_sleep(dt):
            clock[0] += dt

        with self.assertRaises(ValueError):
            module._hide_toolbar(
                ["floorp"],
                "/tmp/unlaunched-profile",
                atspi=atspi,
                pid_lookup=lambda _: None,
                popen=lambda *a, **k: None,
                sleep=fake_sleep,
                monotonic=lambda: clock[0],
            )
        self.assertEqual(other_events, {"toggled": 0, "closed": 0})

    def test_register_refuses_symlinked_profile_or_registry(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            real = root / "real"
            real.mkdir()
            link = root / "link"
            link.symlink_to(real)
            with self.assertRaises(ValueError):
                module.register(str(link), "{id}")

            ssb = real / "ssb"
            ssb.mkdir()
            target = root / "outside.json"
            target.write_text("{}")
            (ssb / "ssb.json").symlink_to(target)
            with self.assertRaises(ValueError):
                module.register(str(real), "{id}")


if __name__ == "__main__":
    unittest.main()
