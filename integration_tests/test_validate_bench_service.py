"""Offline checks for the operator's live validator. Never connect to the installed socket."""

from __future__ import annotations

import io
import json
import signal
import socket
import struct
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from unittest.mock import Mock, call, patch

import configure_radio as radio
import configure_radio_service as service
import validate_bench_service as validator
from configure_evidence import Missing, UnsafeDevice
from test_configure_radio_service import (
    CFG,
    DHCP_POLICY,
    LEASE,
    REFERENCE_MAC,
    SETUP,
    connection,
    fake_radio,
)

BASE = validator.Baseline(7, True, "yes", [{"dst": "default", "dev": "eth0"}])
UNIT = "ruuvi-bench@76-1234-1001.service"
ACTIVE = f"ActiveState=active\nId={UNIT}\nMainPID=42\n"
INFO = "wiphy 1\ntype monitor\nchannel 6 (2437 MHz), width: 20 MHz\n"
AP = f"2437 MHz:{REFERENCE_MAC}:{CFG.ssid}\n"


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        for redirect in (redirect_stdout, redirect_stderr):
            context = redirect(self.out)
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)
        self.connect = self.stub(service.RadioClient, "connect")
        self.command = self.stub(radio, "command", side_effect=AssertionError("unexpected system command"))
        self.stub(validator.time, "sleep")

    def stub(self, obj, name, **kwargs):
        replacement = patch.object(obj, name, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def preflight(self):
        self.stub(validator.os, "geteuid", return_value=1001)
        self.stub(validator.Path, "read_bytes", return_value=b"{}")
        self.stub(validator.Config, "parse", return_value=CFG)
        self.stub(validator, "worker_pid", return_value=42)
        self.stub(validator, "instance", return_value=UNIT)
        self.command.side_effect = None
        self.command.return_value = "active\n"
        self.connect.return_value.call.side_effect = [True, validator.assessment.VERSION]
        return self.stub(validator, "snapshot", return_value=BASE)

    @contextmanager
    def session(self, scans):
        station = fake_radio()
        station.scan.side_effect = scans
        station.wifi = CFG.adapter
        station.cleanup.side_effect = lambda _name, action: action()
        with connection(station, DHCP_POLICY) as (client, worker):
            self.connect.return_value = client
            with patch.object(client, "close", wraps=client.close) as close:
                yield station, close
            self.assertTrue(worker.result(timeout=2))
            station.close.assert_called_once()

    def test_check_uses_synthetic_dhcp_and_never_reserves(self):
        self.preflight()
        self.assertEqual(0, validator.main(["--check"]))
        client = self.connect.return_value
        self.assertEqual([call("dhcp_check"), call("assessment", gw_mac=CFG.mac)], client.call.call_args_list)
        client.reserve.assert_not_called()
        self.assertNotIn(CFG.mac, self.out.getvalue())

    def test_refuse_implicit_live_mode_and_incompatible_stop_options(self):
        for options in ([], ["--li"], ["--check", "--live"], ["--check", "--case", "monitor"],
                        ["--live", "--case", "disconnect", "--systemctl-stop"]):
            with self.subTest(options=options), self.assertRaises(SystemExit):
                validator.main(options)
        self.connect.assert_not_called()

    def test_refuse_root_before_reading_settings(self):
        self.stub(validator.os, "geteuid", return_value=0)
        settings = self.stub(validator.Path, "read_bytes")
        self.assertEqual(1, validator.main(["--live"]))
        settings.assert_not_called()
        self.connect.assert_not_called()

    def test_no_substitution_for_absent_adapter_or_existing_monitor(self):
        self.stub(validator.Path, "exists", side_effect=[True, False, False])
        with self.assertRaisesRegex(Missing, "wpsmon0"):
            validator.snapshot(CFG)
        with self.assertRaisesRegex(Missing, "absent"):
            validator.snapshot(CFG)
        self.command.assert_not_called()

    def test_restoration_retries_transient_state(self):
        self.stub(validator, "snapshot", side_effect=[Missing("busy"), BASE._replace(up=False), BASE])
        validator.check_restoration(CFG, BASE)
        self.assertIn("PASS", self.out.getvalue())

    def test_restoration_checks_each_field(self):
        for field, value in zip(BASE._fields, (8, False, "no", [])):
            with self.subTest(field=field), patch.object(validator.time, "monotonic", side_effect=[0, 61]), \
                    patch.object(validator, "snapshot", return_value=BASE._replace(**{field: value})), \
                    self.assertRaisesRegex(Missing, field):
                validator.check_restoration(CFG, BASE)

    def test_unverified_cleanup_blocks_remaining_cases(self):
        self.preflight()
        self.stub(validator.sys.stdin, "isatty", return_value=True)
        exercise = self.stub(validator, "exercise")
        cleanup = self.stub(validator, "check_restoration", side_effect=Missing("unverified"))
        self.assertEqual(1, validator.main(["--live"]))
        exercise.assert_called_once_with(CFG, "hotspot", False)
        cleanup.assert_called_once_with(CFG, BASE)

    def test_failed_session_still_checks_restoration_without_exposing_data(self):
        self.preflight()
        self.stub(validator, "exercise", side_effect=ValueError(CFG.wifi_password))
        cleanup = self.stub(validator, "check_restoration")
        self.assertEqual(1, validator.main(["--live", "--case", "monitor"]))
        cleanup.assert_called_once_with(CFG, BASE)
        self.assertNotIn(CFG.wifi_password, self.out.getvalue())

    def test_optional_guide_checks_browser_or_runs_read_only_current_uplink(self):
        self.stub(validator, "configuration", return_value=CFG)
        self.stub(validator.Path, "is_file", return_value=True)
        execute = self.stub(validator.subprocess, "run")
        execute.return_value.returncode = 0
        for live, args in ((False, ["--check-browser"]), (True, ["--live", "--uplink", "current", "--no-uart"])):
            validator.guide(validator.HERE, CFG, live=live)
            execute.assert_called_with([str(validator.HERE / ".venv/bin/python"), "-E", "-B",
                                        str(validator.HERE / "configure_hotspot.py"), *args],
                                       cwd=validator.HERE, check=False)

    def test_guide_must_use_same_bench(self):
        self.stub(validator, "configuration", return_value=replace(CFG, adapter="wlan9"))
        execute = self.stub(validator.subprocess, "run")
        with self.assertRaisesRegex(Missing, "settings differ"):
            validator.guide(validator.HERE, CFG, live=True)
        execute.assert_not_called()

    def test_failed_guide_still_verifies_cleanup(self):
        self.preflight()
        self.stub(validator.sys.stdin, "isatty", return_value=True)
        self.stub(validator.Path, "is_file", return_value=True)
        self.stub(validator.subprocess, "run").return_value.returncode = 2
        cleanup = self.stub(validator, "check_restoration")
        exercise = self.stub(validator, "exercise")
        self.assertEqual(1, validator.main(["--live", "--guide-dir", str(validator.HERE)]))
        cleanup.assert_called_once_with(CFG, BASE)
        exercise.assert_not_called()

    def test_selected_case_rechecks_socket_access_after_restoration(self):
        self.preflight()
        self.stub(validator, "exercise")
        self.assertEqual(0, validator.main(["--live", "--case", "monitor"]))
        self.assertEqual(4, self.connect.call_count)

    def test_lan_probe_uses_only_the_independent_on_link_route(self):
        get = self.stub(validator, "get", return_value=(401, b""))
        host, source = "192.0.2.10", "192.0.2.20"
        for extra in ({"dev": CFG.adapter}, {"gateway": "192.0.2.1"}, {"dev": "lo"}, {}):
            route = {"dev": "eth0", "prefsrc": source, **extra}
            self.command.side_effect = [host + " STREAM\n", json.dumps([route])]
            if extra:
                with self.assertRaises(Missing):
                    validator.lan(CFG)
                get.assert_not_called()
            else:
                self.assertEqual((host, "eth0", source, 401), validator.lan(CFG))
                get.assert_called_once_with("eth0", source, host, "/auth")

    def test_hotspot_join_identity_release_and_two_valid_closure_scans(self):
        lan = self.stub(validator, "lan", side_effect=[("eth0", 401), ConnectionError(), ("eth0", 401)])
        info = json.dumps({"DEVICE_ADDR": CFG.mac, "DEVICE_ID": CFG.device_id}).encode()
        get = self.stub(validator, "get", side_effect=[(200, info), (200, b"Ruuvi Gateway Setup Wizard")])
        scans = [None, None, SETUP, None, radio.ScanFailure("missed"), None, None]
        with self.session(scans) as (station, close), patch("builtins.input", return_value=""):
            validator.exercise(CFG, "hotspot", False)
            station.join.assert_called_once_with(SETUP)
            station.leave.assert_called_once()
            close.assert_called_once()
        self.assertEqual(len(scans), station.scan.call_count)
        self.assertEqual(3, lan.call_count)
        self.assertEqual([call(CFG.adapter, LEASE, radio.SETUP_IP, path) for path in ("/info.json", "/")],
                         get.call_args_list)

    def test_mismatched_gateway_closes_without_further_requests(self):
        self.stub(validator, "lan")
        get = self.stub(validator, "get", return_value=(200, b'{"DEVICE_ADDR":"AA:BB:CC:DD:EE:01"}'))
        with self.session([None, SETUP]), patch("builtins.input", return_value=""), self.assertRaises(UnsafeDevice):
            validator.exercise(CFG, "hotspot", False)
        get.assert_called_once()

    def test_cancellation_happens_after_take_without_button_or_join(self):
        self.stub(validator, "lan")
        interrupt = self.stub(signal, "raise_signal", side_effect=KeyboardInterrupt)
        with self.session([None]) as (station, close), patch("builtins.input") as button:
            validator.exercise(CFG, "cancel", False)
            station.take_adapter.assert_called_once()
            station.scan.assert_called_once()
            interrupt.assert_called_once_with(signal.SIGINT)
            button.assert_not_called()
            station.join.assert_not_called()
            close.assert_called_once()

    def test_monitor_close_and_unannounced_disconnect(self):
        self.command.side_effect = lambda *args, **_: AP if args[0] == "nmcli" else INFO
        with patch.object(validator.assessment, "Monitor") as monitor:
            for case in ("monitor", "disconnect"):
                monitor.reset_mock()
                with self.subTest(case=case), self.session([None]) as (station, close):
                    validator.exercise(CFG, case, False)
                    self.assertEqual(case == "monitor", close.called)
                monitor.assert_called_once_with(station, {"op": "reference", "bssid": REFERENCE_MAC, "frequency": 2437})
                # A full scan first switches to station mode. Cleanup follows monitor startup.
                self.assertEqual([call.remove(), call.start(), call.remove()], monitor.return_value.method_calls)

    def test_missing_or_ambiguous_reference_prevents_takeover(self):
        for row in ("", "5180 MHz:" + REFERENCE_MAC + ":" + CFG.ssid, AP + AP.replace(REFERENCE_MAC, SETUP.bssid)):
            self.command.side_effect = None
            self.command.return_value = row
            with self.session([]) as (station, _), self.assertRaisesRegex(Missing, "one 2.4 GHz"):
                validator.exercise(CFG, "monitor", False)
            station.take_adapter.assert_not_called()

    def test_stop_keeps_socket_open_for_admin_and_checks_before_monitor_setup(self):
        pid = self.stub(validator, "worker_pid", return_value=42)
        unit = self.stub(validator, "instance", return_value=UNIT)
        monitor = self.stub(validator, "monitor")

        def stop(channel, worker, name, automatic):
            self.assertGreaterEqual(channel.fileno(), 0)
            self.assertEqual((42, UNIT, False), (worker, name, automatic))
            monitor.assert_called_once_with(self.connect.return_value, CFG)

        shutdown = self.stub(validator, "stop_worker", side_effect=stop)
        with self.session([]) as (_, close):
            validator.exercise(CFG, "stop", False)
            pid.assert_called_once_with(self.connect.return_value.channel)
            unit.assert_called_once_with(42)
            shutdown.assert_called_once()
            close.assert_not_called()

    def test_worker_uses_fresh_root_credentials(self):
        channel = Mock()
        channel.send.side_effect = len
        for uid, flags in ((0, 0), (1001, 0), (0, socket.MSG_CTRUNC), (0, socket.MSG_TRUNC)):
            ancillary = [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack("iII", 42, uid, 0))]
            channel.recvmsg.return_value = (b'{"ok":3}', ancillary, flags, None)
            if uid or flags:
                with self.assertRaises(Missing):
                    validator.worker_pid(channel)
            else:
                self.assertEqual(42, validator.worker_pid(channel))
            self.assertEqual(call(socket.SOL_SOCKET, socket.SO_PASSCRED, 0), channel.setsockopt.call_args)

    def test_instance_requires_unique_matching_active_worker(self):
        other = ACTIVE.replace("42", "43").replace("76-", "77-")
        self.command.side_effect = [other + "\n" + ACTIVE, other, ACTIVE + "\n" + ACTIVE,
                                    ACTIVE.replace("active", "inactive"), ACTIVE.replace(UNIT, "unrelated.service")]
        self.assertEqual(UNIT, validator.instance(42))
        for _ in range(4):
            with self.assertRaises(Missing):
                validator.instance(42)

    def test_worker_change_prevents_stop(self):
        self.command.side_effect = [ACTIVE.replace("76-", "77-")]
        with self.assertRaisesRegex(Missing, "changed"):
            validator.stop_worker(Mock(), 42, UNIT, True)
        self.command.assert_called_once()

    def test_automatic_stop_targets_only_the_verified_unit_and_waits_for_exit(self):
        channel = Mock()
        channel.recv.return_value = b""
        self.command.side_effect = [ACTIVE, "", "ActiveState=deactivating\nResult=success",
                                    "ActiveState=inactive\nResult=success"]
        validator.stop_worker(channel, 42, UNIT, True)
        self.assertEqual(call("systemctl", "--no-ask-password", "stop", UNIT, timeout=135),
                         self.command.call_args_list[1])
        channel.recv.assert_called_once_with(1)

    def test_manual_stop_does_not_run_stop_or_accept_a_failed_unit(self):
        channel = Mock()
        channel.recv.return_value = b""
        self.command.side_effect = [ACTIVE, "ActiveState=failed\nResult=exit-code"]
        with self.assertRaisesRegex(Missing, "failed service stop"):
            validator.stop_worker(channel, 42, UNIT, False)
        self.assertIn(f"sudo systemctl stop {UNIT}", self.out.getvalue())
        self.assertTrue(all(args[1] == "show" for args, _ in self.command.call_args_list))


if __name__ == "__main__":
    unittest.main()
