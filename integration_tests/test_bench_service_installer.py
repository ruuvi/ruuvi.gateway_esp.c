"""Exercise the Bash installer in a disposable tree without sudo, systemd, host accounts or radios."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = "ruuvi-bench-service"
SOCKET = "ruuvi-bench.socket"
HELPERS = ("configure_radio_service.py", "configure_radio.py", "configure_evidence.py", "configure_assessment.py")
MAC = "11:22:33:44:aB:0c"
PRIVATE = "private-value-never-copy"
# The test PATH contains only these stubs and explicitly selected filesystem utilities.
STUB = r'''#!/bin/bash
set -eu
cd "$FAKE_HOST"
case ${0##*/} in
    id)
        case $1 in
            -u) echo 1001 ;;
            -nG) if [[ -f member ]]; then echo "operator ruuvi-bench"; else echo operator; fi ;;
        esac ;;
    getent)
        [[ $1 == group && $2 == ruuvi-bench && -f group ]] || exit 2
        users=""
        if [[ -f member ]]; then users=operator; fi
        if [[ -f other ]]; then users=${users:+$users,}someone; fi
        gid=1234
        if [[ -s group ]]; then gid=$(<group); fi
        echo "ruuvi-bench:x:$gid:$users" ;;
    groupadd) [[ $* == "--system ruuvi-bench" && ! -f group ]]; touch group ;;
    groupdel) [[ $1 == ruuvi-bench && ! -f member && ! -f other ]]; rm group ;;
    gpasswd)
        [[ $2 == operator && $3 == ruuvi-bench ]]
        case $1 in
            --add) [[ ! -f member ]]; touch member ;;
            --delete) rm member ;;
            *) exit 1 ;;
        esac ;;
    systemctl)
        echo "$*" >> systemctl.log
        case $1 in
            list-units) if [[ -f busy ]]; then echo active-session; fi ;;
            is-active) [[ -f active ]] ;;
            start)
                if [[ -f fail-start ]]; then rm fail-start; exit 8; fi
                if [[ -f check-record ]]; then
                    cp var/lib/ruuvi-bench-install/adapter.json record-at-start
                fi
                touch active ;;
            stop) rm active ;;
            daemon-reload)
                if [[ -f replace-group-on-reload ]]; then echo 9999 > group; fi ;;
            enable)
                [[ $* == 'enable ruuvi-bench.socket' || $* == 'enable --now ruuvi-bench.socket' ]]
                unit="$PWD/etc/systemd/system/ruuvi-bench.socket"
                link="$PWD/etc/systemd/system/sockets.target.wants/ruuvi-bench.socket"
                mkdir -p "${link%/*}"
                if [[ ! -L $link ]]; then ln -s "$unit" "$link"; fi
                if [[ $2 == --now ]]; then touch active; fi
                if [[ -f fail-enable ]]; then exit 9; fi ;;
            *) exit 1 ;;
        esac ;;
    setpriv)
        [[ $* == "--reuid 1001 --regid 1001 --init-groups --no-new-privs -- /usr/bin/python3 "* ]]
        shift 7
        if [[ $7 == save && -f edit-settings ]]; then
            # An operator edits the file while another client tries to connect.
            if [[ -f active ]]; then touch busy; fi
            cat edit-settings > "$6/.test_results/secrets.json"
        fi
        exec "$@" ;;
    nmcli)
        case $* in
            *"device status") cat stations ;;
            "radio wifi") echo enabled ;;
            *) exit 1 ;;
        esac ;;
    iw)
        case $* in
            dev) printf 'phy#1\n\tInterface wlan1\nphy#2\n\tInterface wlan2\n' ;;
            "dev wlan1 info") printf 'wiphy 1\ntype managed\n' ;;
            "dev wlan2 info") printf 'wiphy 2\ntype managed\n' ;;
            "phy phy1 info"|"phy phy2 info") echo '* 2412 MHz [1]' ;;
            *) exit 1 ;;
        esac ;;
    *) exit 1 ;;
esac
'''


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source tree"
        self.script = self.source / SCRIPT
        self.bin = self.root / "bin"
        self.library = self.root / "usr/local/lib/ruuvi-bench"
        self.units = self.root / "etc/systemd/system"
        self.link = self.units / "sockets.target.wants" / SOCKET
        self.policy = self.root / "etc/ruuvi-bench.conf"
        self.state = self.root / "var/lib/ruuvi-bench-install"
        self.secrets = self.source / ".test_results/secrets.json"
        self.stations = self.root / "stations"
        for path in (self.bin, self.units, self.library.parent, self.secrets.parent, self.state.parent):
            path.mkdir(parents=True)
        for tool in ("cat", "cmp", "cp", "cut", "dirname", "find", "flock", "install", "ln", "mkdir", "mktemp",
                     "mv", "readlink", "realpath", "rm", "rmdir", "stat", "touch"):
            (self.bin / tool).symlink_to(Path("/usr/bin") / tool)
        for tool in ("id", "getent", "groupadd", "groupdel", "gpasswd", "systemctl", "setpriv", "nmcli", "iw"):
            fake = self.bin / tool
            fake.write_text(STUB)
            fake.chmod(0o700)
        for name in (*HELPERS, SOCKET, "ruuvi-bench@.service"):
            shutil.copyfile(HERE / name, self.source / name)
        for adapter in ("wlan1", "wlan2"):
            device = self.root / "sys/class/net" / adapter / "device"
            device.with_name("usb1").mkdir(parents=True)
            device.symlink_to("usb1")
        radio = self.source / "configure_radio.py"
        radio.write_text(radio.read_text().replace('"/sys/class/net"', f'"{self.root}/sys/class/net"'))
        self.stations.write_text("eth0:ethernet:connected\nwlan1:wifi:disconnected\n")
        self.secrets.write_text(json.dumps({"gw_mac": MAC, "wifi_password": PRIVATE}))

        # Relocate a copy, leaving no environment override or privilege bypass in the real installer.
        script = (HERE / SCRIPT).read_text()
        script = script.replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin", "PATH=" + str(self.bin))
        for prefix in ("/etc/", "/var/lib/", "/usr/local/"):
            script = script.replace(prefix, str(self.root) + prefix)
        script = script.replace("$EUID == 0", f"$EUID == {os.geteuid()}")
        script = script.replace("-o root -g root", f"-o {os.geteuid()} -g {os.getegid()}")
        script = script.replace(" == 0:700", f" == {os.geteuid()}:700").replace('") == 0 &&', f'") == {os.geteuid()} &&')
        self.assertIn("PATH=" + str(self.bin), script)
        self.assertIn("state=" + str(self.state), script)
        self.assertIn("units=" + str(self.units), script)
        self.assertIn("library=" + str(self.library), script)
        self.assertIn("policy=" + str(self.policy), script)
        self.script.write_text(script)
        self.script.chmod(0o700)

    def invoke(self, *args, ok=True, user="operator", answer="1\n"):
        result = subprocess.run([str(self.script), *args], cwd=self.root, input=answer,
                                env={"SUDO_UID": "1001", "SUDO_GID": "1001", "SUDO_USER": user,
                                     "FAKE_HOST": str(self.root)}, text=True, capture_output=True, timeout=10, check=False)
        output = result.stdout + result.stderr
        self.assertEqual(ok, result.returncode == 0, output)
        for secret in (PRIVATE, MAC):
            self.assertNotIn(secret, output)
        return output

    def assert_clean(self):
        for path in (self.state, self.library, self.policy, self.units / SOCKET, self.units / "ruuvi-bench@.service",
                     self.link.parent, self.root / "group", self.root / "member", self.root / "active"):
            self.assertFalse(path.exists() or path.is_symlink(), path)
        self.assertFalse(list(self.state.parent.glob(".ruuvi-bench.*")))

    def test_mandatory_subcommand_and_operator(self):
        for args in ((), ("bad",), ("install", "extra"), ("uninstall", "extra"), ("uninstall", "--dhcp-only"),
                     ("uninstall", "--lan-only"), ("install", "--lan-only", "--dhcp-only")):
            self.assertIn("Usage", self.invoke(*args, ok=False))
        self.invoke("install", user="", ok=False)
        self.assert_clean()

    def test_dhcp_only_needs_no_station_or_credentials_and_does_not_edit_settings(self):
        self.stations.unlink()
        self.invoke("install", "--dhcp-only", ok=False)
        self.assert_clean()
        original = json.dumps({"gw_mac": MAC, "gw_hostname": "gateway.local"})
        self.secrets.write_text(original)
        self.invoke("install", "--dhcp-only", answer="")
        self.assertEqual(f"- {MAC.upper()} gateway.local\n", self.policy.read_text())
        self.assertEqual(0o600, self.policy.stat().st_mode & 0o777)
        self.assertIn("up to date", self.invoke("install", "--dhcp-only", answer=""))
        self.assertFalse((self.state / "adapter.json").exists())
        self.invoke("uninstall")
        self.assertEqual(original, self.secrets.read_text())
        self.assert_clean()

    def test_lan_only_without_radio_is_idempotent_and_can_be_restricted_to_dhcp(self):
        self.stations.unlink()
        self.assertIn("gw_hostname", self.invoke("install", "--lan-only", ok=False))
        self.assert_clean()
        original = json.dumps({"gw_mac": MAC, "gw_hostname": "gateway.local", "gw_id": PRIVATE})
        self.secrets.write_text(original)
        self.invoke("install", "--lan-only", answer="")
        self.assertEqual(f"- {MAC.upper()} gateway.local lan\n", self.policy.read_text())
        self.assertEqual(0o600, self.policy.stat().st_mode & 0o777)
        self.assertIn("up to date", self.invoke("install", "--lan-only", answer=""))
        self.assertFalse((self.state / "adapter.json").exists())
        self.invoke("install", "--dhcp-only")
        self.assertEqual(f"- {MAC.upper()} gateway.local\n", self.policy.read_text())
        self.invoke("uninstall")
        self.assertEqual(original, self.secrets.read_text())
        self.assert_clean()

    def test_combined_policy_retains_only_gateway_identity_host_and_adapter(self):
        data = {"gw_mac": MAC, "gw_hostname": "192.0.2.10", "gw_id": PRIVATE, "wifi_password": PRIVATE}
        self.secrets.write_text(json.dumps(data))
        self.invoke("install")
        self.assertEqual(f"wlan1 {MAC.upper()} 192.0.2.10\n", self.policy.read_text())
        self.assertIn("up to date", self.invoke("install"))
        self.invoke("install", "--lan-only")
        self.assertEqual(f"- {MAC.upper()} 192.0.2.10 lan\n", self.policy.read_text())
        self.invoke("install", "--dhcp-only")
        self.assertEqual(f"- {MAC.upper()} 192.0.2.10\n", self.policy.read_text())
        self.assertEqual("wlan1", json.loads(self.secrets.read_text())["wifi_adapter"])
        self.invoke("install", answer="")
        self.assertEqual(f"wlan1 {MAC.upper()} 192.0.2.10\n", self.policy.read_text())
        self.invoke("uninstall")
        self.assertEqual(data, json.loads(self.secrets.read_text()))
        self.assert_clean()

    def test_invalid_capture_target_rejected_before_installation(self):
        for host in (123, "--help", "host\nsecond", "http://gateway.local", "host "):
            with self.subTest(host=host):
                self.secrets.write_text(json.dumps({"gw_mac": MAC, "gw_hostname": host}))
                self.assertIn("gw_hostname", self.invoke("install", ok=False))
                self.assert_clean()

    def test_repeated_install_and_uninstall_without_inputs(self):
        self.invoke("install")
        self.assertEqual("wlan1 AB0C\n", self.policy.read_text())
        self.assertEqual(0o600, self.policy.stat().st_mode & 0o777)
        self.assertEqual(0o700, self.state.stat().st_mode & 0o777)
        self.assertTrue(self.link.is_symlink() and (self.root / "active").exists())
        self.assertTrue((self.root / "member").is_file())
        self.assertEqual(set(HELPERS), {f.name for f in self.library.iterdir()})
        for name in HELPERS:
            self.assertEqual((self.source / name).read_bytes(), (self.library / name).read_bytes())
        self.assertIn("up to date", self.invoke("install"))
        self.assertEqual(1, (self.root / "systemctl.log").read_text().count("enable ruuvi-bench.socket"))
        self.secrets.unlink()
        self.stations.unlink()
        self.invoke("uninstall")
        self.invoke("uninstall")
        self.assert_clean()

    def test_fail_before_changes_for_invalid_input_or_adapter_count(self):
        for raw in ("{", "{}", '{"gw_mac": 1}', '{"gw_mac":"00:00:00:00:00:00"}',
                    '{"gw_mac":"invalid"}', '{"gw_mac":"x","gw_mac":"11:22:33:44:55:66"}'):
            self.secrets.write_text(raw)
            self.invoke("install", ok=False)
        self.secrets.unlink()
        self.invoke("install", ok=False)
        self.secrets.write_text(json.dumps({"gw_mac": MAC}))
        self.stations.write_text("wlan1:wifi:connected\n")
        self.assertIn("No eligible", self.invoke("install", ok=False))
        self.assert_clean()

    def test_existing_adapter_wins_and_no_prompt_or_write_is_needed(self):
        self.stations.write_text("wlan1:wifi:disconnected\nwlan2:wifi:disconnected\n")
        data = {"gw_mac": MAC, "wifi_password": PRIVATE, "wifi_adapter": "wlan2", "last": [1, 2]}
        self.secrets.write_text(json.dumps(data))
        original = self.secrets.stat()
        for _ in range(2):
            self.assertNotIn("Select an adapter", self.invoke("install", answer=""))
            self.assertEqual("wlan2 AB0C\n", self.policy.read_text())
            self.assertEqual(original.st_ino, self.secrets.stat().st_ino)
        self.invoke("uninstall")
        self.assertEqual(json.dumps(data), self.secrets.read_text())
        self.assert_clean()

    def test_current_service_can_fill_an_empty_setting_without_restarting(self):
        self.invoke("install")
        data = {"gw_mac": MAC, "wifi_adapter": None, "wifi_password": PRIVATE, "other": 7}
        self.secrets.write_text(json.dumps(data))
        output = self.invoke("install", answer="1\n")
        self.assertIn("Select an adapter", output)
        self.assertIn("up to date", output)
        self.assertEqual(1, (self.root / "systemctl.log").read_text().count("enable ruuvi-bench.socket"))
        saved = json.loads(self.secrets.read_text())
        self.assertEqual(["gw_mac", "wifi_password", "wifi_adapter", "other"], list(saved))
        self.assertEqual("wlan1", saved["wifi_adapter"])
        self.invoke("uninstall")
        self.assertEqual(data, json.loads(self.secrets.read_text()))
        self.assert_clean()

    def test_missing_device_prompts_and_saves_only_the_selected_interface(self):
        self.stations.write_text("wlan2:wifi:disconnected\nwlan1:wifi:disconnected\neth0:ethernet:connected\n")
        original = {"uart_port": "/dev/ttyUSB3", "gw_mac": MAC, "wifi_adapter": "wlan99", "users": ["Ä", 3],
                    "wifi_password": PRIVATE, "last": 1}
        self.secrets.write_text(json.dumps(original))
        output = self.invoke("install", answer="9\n2\n")
        self.assertIn("absent", output)
        self.assertIn("1. wlan1", output)
        self.assertIn("2. wlan2", output)
        self.assertNotIn("eth0", output)
        self.assertEqual("wlan2 AB0C\n", self.policy.read_text())
        saved = json.loads(self.secrets.read_text())
        self.assertEqual(["uart_port", "gw_mac", "users", "wifi_password", "wifi_adapter", "last"], list(saved))
        self.assertEqual({**original, "wifi_adapter": "wlan2"}, saved)
        self.assertEqual(0o600, self.secrets.stat().st_mode & 0o777)
        self.assertEqual(os.geteuid(), self.secrets.stat().st_uid)
        self.assertNotIn(PRIVATE, (self.state / "adapter.json").read_text())
        self.assertNotIn("Select an adapter", self.invoke("install", answer=""))
        self.invoke("uninstall")
        restored = json.loads(self.secrets.read_text())
        self.assertEqual(original, restored)
        self.assertEqual(list(original), list(restored))
        self.assert_clean()

    def test_selection_cancel_or_eof_keeps_private_file_and_host_unchanged(self):
        before = self.secrets.read_bytes()
        for answer in ("q\n", "", "invalid\n", "0\n"):
            self.assertIn("1. wlan1", self.invoke("install", ok=False, answer=answer))
            self.assertEqual(before, self.secrets.read_bytes())
            self.assert_clean()
        self.invoke("install", answer="wlan1\n")
        self.assertEqual("wlan1", json.loads(self.secrets.read_text())["wifi_adapter"])

    def test_saved_busy_station_is_never_replaced(self):
        self.stations.write_text("wlan1:wifi:connected\nwlan2:wifi:disconnected\n")
        self.secrets.write_text(json.dumps({"gw_mac": MAC, "wifi_adapter": "wlan1"}))
        self.assertIn("disconnected", self.invoke("install", ok=False))
        self.assert_clean()

    def test_nested_fields_are_ignored_and_preserved_without_migration(self):
        nested = {"uart_port": "/dev/ttyUSB2", "wifi_adapter": "wlan1"}
        data = {"first": True, "wifi_password": PRIVATE, "configure_button": nested, "gw_mac": MAC}
        self.secrets.write_text(json.dumps(data))
        self.stations.write_text("wlan1:wifi:disconnected\nwlan2:wifi:disconnected\n")
        self.assertIn("Select an adapter", self.invoke("install", answer="2\n"))
        saved = json.loads(self.secrets.read_text())
        self.assertEqual(["first", "wifi_password", "wifi_adapter", "configure_button", "gw_mac"], list(saved))
        self.assertEqual({**data, "wifi_adapter": "wlan2"}, saved)
        self.assertEqual("wlan2 AB0C\n", self.policy.read_text())
        saved["first"] = False
        self.secrets.write_text(json.dumps(saved))
        self.invoke("uninstall")
        restored = json.loads(self.secrets.read_text())
        self.assertEqual({**data, "first": False}, restored)
        self.assertEqual(list(nested), list(restored["configure_button"]))

    def test_user_adapter_edit_survives_uninstall(self):
        self.invoke("install")
        updated = {"gw_mac": MAC, "wifi_adapter": "wlan2"}
        self.secrets.write_text(json.dumps(updated))
        self.invoke("uninstall")
        self.assertEqual(json.dumps(updated), self.secrets.read_text())

    def test_preserves_manual_installation_and_first_backup_on_update(self):
        self.library.mkdir(mode=0o755)
        self.link.parent.mkdir()
        for file in (self.root / "active", self.root / "member", self.root / "group", self.library / "other"):
            file.touch()
        original = [self.library / HELPERS[0], self.units / SOCKET, self.policy]
        for file in original:
            file.write_text("original")
            file.chmod(0o640)
        self.link.symlink_to(self.units / SOCKET)
        self.invoke("install")
        self.secrets.write_text('{"gw_mac":"11:22:33:44:55:66"}')
        self.invoke("install")
        self.assertEqual("wlan1 5566\n", self.policy.read_text())
        self.invoke("uninstall")
        for file in original:
            self.assertEqual("original", file.read_text())
            self.assertEqual(0o640, file.stat().st_mode & 0o777)
        self.assertTrue(self.link.is_symlink() and (self.root / "active").exists())
        self.assertTrue((self.root / "member").exists() and (self.root / "group").exists())
        self.assertTrue((self.library / "other").exists())
        self.assertFalse((self.library / HELPERS[1]).exists())

    def test_replaced_existing_group_blocks_uninstall_before_any_changes(self):
        group = self.root / "group"
        group.write_text("2345")
        self.invoke("install")
        self.assertIn("up to date", self.invoke("install"))
        group.write_text("9876")
        self.assertIn("group has been replaced", self.invoke("uninstall", ok=False))
        self.assertTrue((self.root / "member").exists())
        self.assertTrue((self.root / "active").exists())
        self.assertTrue(self.policy.exists() and self.state.exists() and self.link.is_symlink())
        self.assertEqual("9876", group.read_text())

        # An update must not add the operator to the replacement group either.
        (self.root / "member").unlink()
        self.assertIn("group has been replaced", self.invoke("install", ok=False))
        self.assertFalse((self.root / "member").exists())
        self.assertTrue((self.root / "active").exists())

    def test_uninstall_rechecks_group_identity_before_removing_membership(self):
        (self.root / "group").touch()
        self.invoke("install")
        (self.root / "replace-group-on-reload").touch()
        self.assertIn("group has been replaced", self.invoke("uninstall", ok=False))
        self.assertTrue((self.root / "member").exists())
        self.assertTrue(self.state.exists())

    def test_legacy_member_marker_requires_a_known_group_id(self):
        # Older installers stored a GID only if they also created the group.
        self.invoke("install")
        (self.state / "add-member").write_text("")
        self.invoke("uninstall")
        self.assert_clean()

        group = self.root / "group"
        group.touch()
        self.invoke("install")
        (self.state / "add-member").write_text("")
        self.assertIn("no recorded group ID", self.invoke("uninstall", ok=False))
        self.assertTrue((self.root / "member").exists())
        self.assertTrue((self.root / "active").exists())
        (self.root / "member").unlink()
        self.invoke("uninstall")
        self.assertTrue(group.exists())
        self.assertFalse(self.state.exists())

    def test_group_and_other_users_survive(self):
        (self.root / "group").touch()
        self.invoke("install")
        self.invoke("uninstall")
        self.assertTrue((self.root / "group").exists())
        self.assertFalse((self.root / "member").exists())
        (self.root / "group").unlink()
        self.invoke("install")
        (self.root / "other").touch()
        self.invoke("uninstall")
        self.assertTrue((self.root / "group").exists())
        self.assertFalse((self.root / "member").exists())

    def test_uninstall_preserves_unmanaged_files_and_ignores_no_install_record(self):
        self.policy.write_text("old policy")
        self.invoke("uninstall")
        self.assertEqual("old policy", self.policy.read_text())
        self.invoke("install")
        (self.library / "other").touch()
        self.invoke("uninstall")
        self.assertTrue((self.library / "other").exists())
        self.assertEqual("old policy", self.policy.read_text())
        self.assertFalse((self.root / "active").exists())
        self.assertFalse(self.link.is_symlink())

    def test_replaced_socket_link_blocks_removal_before_changing_anything(self):
        self.invoke("install")
        self.link.unlink()
        self.link.symlink_to(self.units / "unrelated.socket")
        self.assertIn("link has changed", self.invoke("uninstall", ok=False))
        self.assertTrue((self.root / "active").exists())
        self.assertTrue(self.link.is_symlink())
        self.assertTrue(self.policy.exists() and self.state.exists())

    def test_failed_install_and_upgrade_roll_back(self):
        fault = self.root / "fail-enable"
        fault.touch()
        original = self.secrets.read_bytes()
        self.invoke("install", ok=False)
        self.assertEqual(original, self.secrets.read_bytes())
        self.assert_clean()
        fault.unlink()
        self.invoke("install")
        self.secrets.write_text('{"gw_mac":"11:22:33:44:55:66"}')
        fault.touch()
        self.invoke("install", ok=False)
        self.assertEqual("wlan1 AB0C\n", self.policy.read_text())
        self.assertTrue((self.root / "active").exists())
        self.invoke("uninstall")
        self.assert_clean()

    def test_settings_conflict_cannot_admit_a_session_during_rollback(self):
        edit = self.root / "edit-settings"
        edit.write_text(json.dumps({"gw_mac": MAC, "operator_edit": 1}))
        self.assertIn("changed during installation", self.invoke("install", ok=False))
        self.assertFalse((self.root / "busy").exists())
        self.assertEqual(edit.read_bytes(), self.secrets.read_bytes())
        self.assert_clean()

        edit.unlink()
        self.invoke("install")
        previous = (self.state / "adapter.json").read_bytes()
        self.secrets.write_text(json.dumps({"gw_mac": "11:22:33:44:55:66"}))
        edit.write_text(json.dumps({"gw_mac": MAC, "operator_edit": 2}))
        self.assertIn("changed during installation", self.invoke("install", ok=False))
        self.assertFalse((self.root / "busy").exists())
        self.assertEqual(edit.read_bytes(), self.secrets.read_bytes())
        self.assertEqual(previous, (self.state / "adapter.json").read_bytes())
        self.assertEqual("wlan1 AB0C\n", self.policy.read_text())
        self.assertTrue((self.root / "active").exists())
        self.invoke("uninstall")
        self.assert_clean()

    def test_socket_starts_only_after_the_install_record_is_published(self):
        (self.root / "check-record").touch()
        self.invoke("install")
        self.assertEqual((self.state / "adapter.json").read_bytes(), (self.root / "record-at-start").read_bytes())
        self.assertEqual("wlan1", json.loads(self.secrets.read_text())["wifi_adapter"])

    def test_start_failure_restores_previous_selection_and_install_record(self):
        original = json.loads(self.secrets.read_text())
        fault = self.root / "fail-start"
        fault.touch()
        self.invoke("install", ok=False)
        self.assertEqual(original, json.loads(self.secrets.read_text()))
        self.assert_clean()

        self.invoke("install")
        saved = json.loads(self.secrets.read_text())
        record = (self.state / "adapter.json").read_bytes()
        (self.root / "sys/class/net/wlan1").rename(self.root / "sys/class/net/unplugged")
        self.stations.write_text("wlan2:wifi:disconnected\n")
        fault.touch()
        self.invoke("install", ok=False)
        self.assertEqual(saved, json.loads(self.secrets.read_text()))
        self.assertEqual(record, (self.state / "adapter.json").read_bytes())
        self.assertEqual("wlan1 AB0C\n", self.policy.read_text())
        self.assertTrue((self.root / "active").exists())
        self.invoke("uninstall")
        self.assertEqual(original, json.loads(self.secrets.read_text()))
        self.assert_clean()

    def test_rejects_symlink_and_busy_sessions(self):
        self.policy.symlink_to(self.secrets)
        self.invoke("install", ok=False)
        self.assertIn(PRIVATE, self.secrets.read_text())
        self.policy.unlink()
        self.invoke("install")
        (self.root / "busy").touch()
        self.invoke("install", ok=False)
        self.invoke("uninstall", ok=False)
        self.assertTrue((self.root / "active").exists())
        (self.root / "busy").unlink()
        self.invoke("uninstall")
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
