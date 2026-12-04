from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest

SCRIPT = (Path(__file__).resolve().parents[1] / 'bin/omarchy-x-panel').read_text()


def function(name):
    return SCRIPT[SCRIPT.index(name + '() {'):].split('\n}', 1)[0] + '\n}\n'


class IdentityTests(unittest.TestCase):
    def resolve(self, saved, marker, clients):
        code = function('resolve') + r'''
X_POPUP=true; X_DISCOVER=false; X_CLASS='^google-chrome$'; RUNDIR=/unused
read_file_safe() { printf '%s' "$MARKER"; }
hypr_json() { printf '%s' "$CLIENTS"; }
find_x() { :; }
resolve "$SAVED"
'''
        return subprocess.check_output(['bash', '-c', code], text=True,
            env={**os.environ, 'SAVED': saved, 'MARKER': marker, 'CLIENTS': json.dumps(clients)}).strip()

    def test_missing_state_recovers_owned_popup(self):
        self.assertEqual(self.resolve('', '0x123|42', [{'address':'0x123','pid':42,'class':'google-chrome'}]), '0x123|42')

    def test_wrong_state_never_adopts_normal_browser_window(self):
        clients = [{'address':'0x123','pid':42,'class':'google-chrome'}, {'address':'0x999','pid':42,'class':'google-chrome'}]
        self.assertEqual(self.resolve('0x999|42', '0x123|42', clients), '0x123|42')

    def test_dead_marker_does_not_adopt_an_unrelated_window(self):
        self.assertEqual(self.resolve('0x999|42', '0x123|42', [{'address':'0x999','pid':42,'class':'google-chrome'}]), '')

    def test_marker_rejects_reused_address_with_different_pid(self):
        self.assertEqual(self.resolve('', '0x123|42', [{'address':'0x123','pid':99,'class':'google-chrome'}]), '')

    def test_force_chromeless_reissues_transition_despite_cached_state(self):
        code = function('ensure_client_fullscreen') + r'''
X_CLIENT_FULLSCREEN=true
window_field() { echo 2; }
hyprctl() { echo "$2" >&3; }
exec 3>&1
ensure_client_fullscreen 0x123 force
'''
        lines=subprocess.check_output(['bash','-c',code],text=True).splitlines()
        self.assertEqual(len(lines),2)
        self.assertIn('client = 0',lines[0])
        self.assertIn('client = 2',lines[1])
        self.assertTrue(all('address:0x123' in line for line in lines))

    def test_force_does_not_change_non_chromium_app_windows(self):
        code = function('ensure_client_fullscreen') + r'''
X_CLIENT_FULLSCREEN=false
hyprctl() { echo unexpected >&3; }
exec 3>&1
ensure_client_fullscreen 0x123 force
'''
        self.assertEqual(subprocess.check_output(['bash','-c',code],text=True), '')

    def restore(self, clients, monitors=None, locked=False, calls=1, tries_file=None):
        with tempfile.TemporaryDirectory() as folder:
            tries = tries_file or os.path.join(folder, 'tries')
            code = ('SPECIAL="special:sidepanelX"\nCHROMELESS_MAX_RETRIES=3\n'
                    + function('write_runtime_file')
                    + function('restore_chromeless') + r'''
X_CLIENT_FULLSCREEN=true; RUNDIR="$TESTDIR"; LOCK="$TESTDIR/lock"; STATE=/unused
CHROMELESS_TRIES="$TRIES_FILE"
read_file_safe() {
  if [ "$1" = "$STATE" ]; then echo '0x123|42'
  elif [ -f "$1" ]; then cat "$1"
  fi
}
resolve() { echo "$1"; }
hypr_json() { case "$2" in clients) printf '%s' "$CLIENTS" ;; monitors) printf '%s' "$MONITORS" ;; esac; }
ensure_client_fullscreen() { echo "restore $1"; }
if [ "$LOCKED" = true ]; then exec 8>>"$LOCK"; flock -n 8; fi
for _ in $(seq 1 "$CALLS"); do restore_chromeless; done
''')
            return subprocess.check_output(['bash', '-c', code], text=True,
                env={**os.environ, 'TESTDIR': folder, 'TRIES_FILE': tries,
                     'CLIENTS': json.dumps(clients), 'MONITORS': json.dumps(monitors or []),
                     'LOCKED': str(locked).lower(), 'CALLS': str(calls)}).splitlines()

    def test_workspace_change_restores_chromeless_visible_panel(self):
        clients = [{'address': '0x123', 'workspace': {'id': 2, 'name': '2'},
                    'monitor': 0, 'pinned': True, 'floating': True, 'fullscreenClient': 0}]
        self.assertEqual(self.restore(clients), ['restore 0x123'])

    def test_restore_chromeless_leaves_hidden_or_busy_panel_alone(self):
        hidden = [{'address': '0x123', 'workspace': self.SP,
                   'monitor': 0, 'pinned': False, 'floating': True, 'fullscreenClient': 0}]
        visible = [{'address': '0x123', 'workspace': {'id': 2, 'name': '2'},
                    'monitor': 0, 'pinned': True, 'floating': True, 'fullscreenClient': 0}]
        self.assertEqual(self.restore(hidden), [])
        self.assertEqual(self.restore(visible, locked=True), [])

    def test_restore_chromeless_bounds_retries_per_workspace_event(self):
        with tempfile.TemporaryDirectory() as folder:
            tries = os.path.join(folder, 'tries')
            pinned = [{'address': '0x123', 'workspace': {'id': 1, 'name': '1'},
                       'monitor': 0, 'pinned': True, 'floating': True, 'fullscreenClient': 0}]
            mon_ws2 = [{'id': 0, 'activeWorkspace': {'id': 2}}]
            # Repeated failures on the same workspace stop after the 3-try budget.
            self.assertEqual(self.restore(pinned, mon_ws2, calls=6, tries_file=tries),
                             ['restore 0x123', 'restore 0x123', 'restore 0x123'])
            # Switching the monitor to another workspace grants a fresh retry budget,
            # even if Hyprland keeps the pinned window's own workspace.id unchanged.
            mon_ws3 = [{'id': 0, 'activeWorkspace': {'id': 3}}]
            self.assertEqual(self.restore(pinned, mon_ws3, calls=4, tries_file=tries),
                             ['restore 0x123', 'restore 0x123', 'restore 0x123'])
            # Once Hyprland reports client fullscreen, the budget file is cleared.
            ok = [{'address': '0x123', 'workspace': {'id': 1, 'name': '1'},
                   'monitor': 0, 'pinned': True, 'floating': True, 'fullscreenClient': 2}]
            self.assertEqual(self.restore(ok, mon_ws3, calls=1, tries_file=tries), [])
            self.assertFalse(os.path.exists(tries))

    def test_widget_bounds_chromeless_retries_and_uses_non_stacking_processes(self):
        qml = (Path(__file__).resolve().parents[1] / 'BarWidget.qml').read_text()
        self.assertIn('chromelessRetriesLeft > 0 && !chromelessProc.running', qml)
        self.assertIn('root.chromelessRetriesLeft -= 1', qml)
        self.assertNotIn('execDetached([root.binPath, "chromeless"])', qml)
        self.assertNotIn('execDetached([root.binPath, "guard-special"])', qml)

    def nobar(self, address):
        code = 'PANEL_TAG=x-panel\n' + function('panel_nobar') + r'''
hyprctl() { echo "$2" >&3; }
exec 3>&1
panel_nobar "$ADDRESS"
'''
        return subprocess.check_output(['bash', '-c', code], text=True,
            env={**os.environ, 'ADDRESS': address}).splitlines()

    def test_floating_workspace_title_bar_is_dropped_by_tag(self):
        lines = self.nobar('0xabc')
        self.assertEqual(len(lines), 2)
        self.assertIn('match = { tag = "x-panel" }', lines[0])
        self.assertIn('["hyprbars:no_bar"] = true', lines[0])
        self.assertIn('tag = "+x-panel", window = "address:0xabc"', lines[1])

    def test_title_bar_rule_never_splices_an_invalid_address(self):
        self.assertEqual(self.nobar('0xabc" }) os.execute("x'), [])

    def guard(self, clients, monitors):
        with tempfile.TemporaryDirectory() as folder:
            code = 'SPECIAL="special:sidepanelX"\n' + function('guard_special') + r'''
GUARD_LOCK="$TESTDIR/guard.lock"; STATE=/unused
read_file_safe() { echo '0xpanel|42'; }
resolve() { echo '0x1|42'; }
hypr_json() { case "$2" in clients) printf '%s' "$CLIENTS" ;; monitors) printf '%s' "$MONITORS" ;; esac; }
hl_move() { echo "move $1 $2 $3" >&3; }
hl_focus() { echo "focus $1" >&3; }
hyprctl() { echo "$2" >&3; }
exec 3>&1
guard_special
'''
            return subprocess.check_output(['bash', '-c', code], text=True,
                env={**os.environ, 'TESTDIR': folder, 'CLIENTS': json.dumps(clients),
                     'MONITORS': json.dumps(monitors)}).splitlines()

    SP = {'id': -98, 'name': 'special:sidepanelX'}

    def test_link_window_in_hidden_panel_workspace_is_moved_out_and_focused(self):
        clients = [{'address': '0x1', 'monitor': 0, 'workspace': self.SP},
                   {'address': '0x2', 'monitor': 0, 'workspace': self.SP}]
        monitors = [{'id': 0, 'name': 'eDP-1', 'focused': True,
                     'activeWorkspace': {'id': 4}, 'specialWorkspace': {'name': 'special:sidepanelX'}}]
        lines = self.guard(clients, monitors)
        self.assertEqual(lines[0], 'move 0x2 4 false')
        self.assertIn('hl.dsp.focus({ monitor = "eDP-1" })', lines[1])
        self.assertIn('toggle_special("sidepanelX")', lines[2])
        self.assertEqual(lines[-1], 'focus 0x2')
        self.assertFalse(any('0x1' in line for line in lines))

    def test_guard_never_opens_a_closed_panel_workspace(self):
        clients = [{'address': '0x1', 'monitor': 0, 'workspace': self.SP}]
        monitors = [{'id': 0, 'name': 'eDP-1', 'focused': True,
                     'activeWorkspace': {'id': 4}, 'specialWorkspace': {'name': ''}}]
        self.assertEqual(self.guard(clients, monitors), [])

    def launch(self, succeeds=True):
        with tempfile.TemporaryDirectory() as folder:
            code = function('launch_or_reuse') + r'''
X_POPUP=true; SCRIPT_DIR=/unused; BROWSER_ARGS=(); STATE="$TESTDIR/state"; CANCEL="$TESTDIR/cancel"
resolve() { if [ -f "$TESTDIR/confirmed" ]; then echo '0x123|42'; fi; }
python3() {
  if [ "${@: -1}" = launch ]; then
    if [ "$SUCCEEDS" = false ]; then return 1; fi
    touch "$TESTDIR/confirmed"
  fi
}
write_state() { echo "$1"; }
apply_layout() { :; }
ensure_float() { :; }
ensure_pin() { :; }
x_clients() { echo 'UNCONFIRMED DISCOVERY' >&2; return 1; }
launch_or_reuse
'''
            return subprocess.run(['bash','-c',code],text=True,capture_output=True,
                env={**os.environ,'TESTDIR':folder,'SUCCEEDS':str(succeeds).lower()})

    def test_popup_launch_waits_for_confirmation_before_saving_state(self):
        result=self.launch()
        self.assertEqual(result.returncode,0)
        self.assertEqual(result.stdout.strip(),'0x123|42')
        self.assertEqual(result.stderr,'')

    def test_failed_popup_launch_cannot_save_unconfirmed_window(self):
        result=self.launch(False)
        self.assertNotEqual(result.returncode,0)
        self.assertEqual(result.stdout,'')
