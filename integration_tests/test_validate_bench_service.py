"""Offline checks for the operator's live validator. Never connect to the installed socket."""

from __future__ import annotations

import gzip
import io
import json
import os
import signal
import socket
import struct
import tempfile
import termios
import unittest
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import ANY, MagicMock, Mock, call, patch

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
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.stub(validator, "HERE", new=Path(temp.name))
        self.results = validator.HERE / ".test_results" / "bench-service"
        self.report = validator.Report(io.StringIO())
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
        snapshots = self.stub(validator, "snapshot", side_effect=[Missing("busy"), BASE._replace(up=False), BASE])
        validator.check_restoration(CFG, BASE)
        self.assertEqual(3, snapshots.call_count)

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
        exercise.assert_called_once_with(CFG, "hotspot", False, ANY)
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
                    validator.lan(CFG, self.report)
                get.assert_not_called()
            else:
                self.assertEqual((host, "eth0", source, 401), validator.lan(CFG, self.report))
                get.assert_called_once_with("eth0", source, host, "/auth", self.report)

    def test_hotspot_join_identity_release_and_two_valid_closure_scans(self):
        lan = self.stub(validator, "lan", side_effect=[("eth0", 401), ConnectionError(), ("eth0", 401)])
        info = json.dumps({"DEVICE_ADDR": CFG.mac, "DEVICE_ID": CFG.device_id}).encode()
        get = self.stub(validator, "get", side_effect=[(200, info), (200, b"Ruuvi Gateway Setup Wizard")])
        scans = [None, None, SETUP, None, radio.ScanFailure("missed"), None, None]
        with self.session(scans) as (station, close), patch("builtins.input", return_value=""):
            validator.exercise(CFG, "hotspot", False, self.report)
            station.join.assert_called_once_with(SETUP)
            station.leave.assert_called_once()
            close.assert_called_once()
        self.assertEqual(len(scans), station.scan.call_count)
        self.assertEqual(3, lan.call_count)
        self.assertEqual([call(CFG.adapter, LEASE, radio.SETUP_IP, path, self.report) for path in ("/info.json", "/")],
                         get.call_args_list)

    def test_mismatched_gateway_closes_without_further_requests(self):
        self.stub(validator, "lan")
        get = self.stub(validator, "get", return_value=(200, b'{"DEVICE_ADDR":"AA:BB:CC:DD:EE:01"}'))
        with self.session([None, SETUP]), patch("builtins.input", return_value=""), self.assertRaises(UnsafeDevice):
            validator.exercise(CFG, "hotspot", False, self.report)
        get.assert_called_once()

    def test_cancellation_happens_after_take_without_button_or_join(self):
        self.stub(validator, "lan")
        interrupt = self.stub(signal, "raise_signal", side_effect=KeyboardInterrupt)
        with self.session([None]) as (station, close), patch("builtins.input") as button:
            validator.exercise(CFG, "cancel", False, self.report)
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
                    validator.exercise(CFG, case, False, self.report)
                    self.assertEqual(case == "monitor", close.called)
                monitor.assert_called_once_with(station, {"op": "reference", "bssid": REFERENCE_MAC, "frequency": 2437})
                # A full scan first switches to station mode. Cleanup follows monitor startup.
                self.assertEqual([call.remove(), call.start(), call.remove()], monitor.return_value.method_calls)

    def test_missing_or_ambiguous_reference_prevents_takeover(self):
        for row in ("", "5180 MHz:" + REFERENCE_MAC + ":" + CFG.ssid, AP + AP.replace(REFERENCE_MAC, SETUP.bssid)):
            self.command.side_effect = None
            self.command.return_value = row
            with self.session([]) as (station, _), self.assertRaisesRegex(Missing, "one 2.4 GHz"):
                validator.exercise(CFG, "monitor", False, self.report)
            station.take_adapter.assert_not_called()

    def test_manual_stop_waits_for_enter_before_preparing_the_worker(self):
        snapshot = self.preflight()
        client = self.connect.return_value
        client.call.side_effect = [True, validator.assessment.VERSION, validator.assessment.VERSION]
        monitor = self.stub(validator, "monitor")
        self.command.side_effect = ["active\n", "ActiveState=inactive\nResult=success"]
        command = f"sudo systemctl stop {UNIT}"

        def ready(prompt):
            self.assertIn("Press Enter", prompt)
            self.assertNotIn(command, self.out.getvalue())
            self.assertEqual(1, snapshot.call_count)  # Preflight only.
            self.assertEqual(3, self.connect.call_count)  # All preflight clients are closed.
            client.reserve.assert_not_called()
            monitor.assert_not_called()
            client.channel.settimeout.assert_not_called()
            return ""

        def stopped(size):
            self.assertEqual(1, size)
            monitor.assert_called_once_with(client, CFG)
            self.assertIn(command, self.out.getvalue())
            client.channel.settimeout.assert_called_once_with(120)
            return b""

        client.channel.recv.side_effect = stopped
        with patch("builtins.input", side_effect=ready) as prompt:
            self.assertEqual(0, validator.main(["--live", "--case", "stop"]))
        prompt.assert_called_once()
        client.channel.recv.assert_called_once_with(1)

    def test_manual_stop_cancel_before_reservation(self):
        self.preflight()
        exercise = self.stub(validator, "exercise")
        with patch("builtins.input", side_effect=KeyboardInterrupt):
            self.assertEqual(2, validator.main(["--live", "--case", "stop"]))
        exercise.assert_not_called()
        _, data, _ = self.results_for_run()
        self.assertEqual("cancelled", data["cases"][-1]["status"])
        self.assertEqual("not_run", data["cases"][-1]["restoration"])

    def test_manual_stop_rechecks_host_after_waiting(self):
        snapshot = self.preflight()
        snapshot.side_effect = [BASE, BASE._replace(ifindex=8)]
        exercise = self.stub(validator, "exercise")
        with patch("builtins.input", return_value="") as prompt:
            self.assertEqual(1, validator.main(["--live", "--case", "stop"]))
        prompt.assert_called_once()
        self.assertIn("host changed since preflight", self.out.getvalue())
        exercise.assert_not_called()

    def test_automatic_stop_skips_readiness_prompt(self):
        self.preflight()
        exercise = self.stub(validator, "exercise")
        with patch("builtins.input") as prompt:
            self.assertEqual(0, validator.main(["--live", "--case", "stop", "--systemctl-stop"]))
        prompt.assert_not_called()
        exercise.assert_called_once_with(CFG, "stop", True, ANY)

    def test_manual_stop_timeout_explains_how_to_retry(self):
        channel = Mock()
        channel.recv.side_effect = socket.timeout
        self.command.side_effect = [ACTIVE]
        with self.assertRaisesRegex(Missing, "manual stop timed out.*--live --case stop"):
            validator.stop_worker(channel, 42, UNIT, False)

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
            validator.exercise(CFG, "stop", False, self.report)
            pid.assert_called_once_with(self.connect.return_value.channel)
            unit.assert_called_once_with(42)
            shutdown.assert_called_once()
            close.assert_not_called()

    @staticmethod
    def response(data: bytes, encoding: str = "", status: int = 200) -> io.BytesIO:
        headers = (f"HTTP/1.1 {status} Test\r\nContent-Length: {len(data)}\r\n"
                   "Set-Cookie: private-cookie\r\nConnection: close\r\n")
        if encoding:
            headers += f"Content-Encoding: {encoding}\r\n"
        return io.BytesIO((headers + "\r\n").encode() + data)

    @contextmanager
    def http(self, *responses):
        # Exercise the real http.client response parser without a network socket.
        channel = MagicMock()
        channel.__enter__.return_value = channel
        channel.makefile.side_effect = responses
        with patch.object(socket, "socket", return_value=channel):
            yield channel

    def get(self, body: bytes, encoding: str = "") -> tuple[int, bytes]:
        with self.http(self.response(body, encoding)):
            return validator.get(CFG.adapter, LEASE, radio.SETUP_IP, "/", self.report)

    def test_gzip_wizard_and_identity_use_decoded_body_and_log_only_metadata(self):
        info = json.dumps({"DEVICE_ADDR": CFG.mac, "DEVICE_ID": CFG.device_id}).encode()
        html = b"<title>Ruuvi Gateway Setup Wizard</title>" + CFG.wifi_password.encode()
        wire = gzip.compress(html)
        self.stub(validator, "lan")
        with self.session([None, SETUP, None, None]) as (station, close), patch("builtins.input", return_value=""), \
                self.http(self.response(gzip.compress(info), "gzip"), self.response(wire, "GZip")) as channel:
            validator.exercise(CFG, "hotspot", False, self.report)
            station.leave.assert_called_once()
            close.assert_called_once()
            self.assertIn(b"Accept-Encoding: gzip", channel.sendall.call_args.args[0])
        request = self.report.data["http"][-1]
        self.assertEqual({"case": None, "path": "/", "encoding": "gzip", "wire_bytes": len(wire), "decoded_bytes": len(html),
                          "status": 200, "at_utc": ANY}, request)
        diagnostics = self.out.getvalue() + self.report.log.getvalue() + json.dumps(self.report.data)
        for secret in (CFG.mac, CFG.device_id, CFG.wifi_password, "private-cookie", LEASE, CFG.adapter):
            self.assertNotIn(secret, diagnostics)

    def test_plain_http_with_or_without_identity_header(self):
        for header in ("", "identity"):
            self.assertEqual((200, b"plain"), self.get(b"plain", header))

    def test_reject_unsupported_or_multiple_encodings_without_echoing_header(self):
        for encoding in ("private-encoding", "gzip, identity"):
            with self.subTest(encoding=encoding), self.assertRaisesRegex(Missing, "unsupported HTTP"):
                self.get(b"private-data", encoding)
        self.assertNotIn("private", self.report.log.getvalue() + json.dumps(self.report.data))

    def test_reject_truncated_corrupt_or_trailing_gzip(self):
        valid = gzip.compress(b"Ruuvi Gateway Setup Wizard")
        for body in (b"not gzip", valid[:-1], valid[:-4] + b"fail", valid + b"extra", valid + valid):
            with self.subTest(size=len(body)), self.assertRaisesRegex(Missing, "gzip"):
                self.get(body, "gzip")
            self.assertIsNone(self.report.data["http"][-1]["decoded_bytes"])

    def test_limit_wire_and_inflated_sizes_separately(self):
        body = b"x" * validator.MAX_BODY
        self.assertEqual((200, body), self.get(body))
        self.assertEqual((200, body), self.get(gzip.compress(body), "gzip"))
        with self.assertRaisesRegex(Missing, "on the wire"):
            self.get(body + b"1")
        with self.assertRaisesRegex(Missing, "decoded HTTP"):
            self.get(gzip.compress(body + b"1"), "gzip")

    def test_http_failure_differs_from_missing_wizard_and_invalid_gzip(self):
        info = json.dumps({"DEVICE_ADDR": CFG.mac, "DEVICE_ID": CFG.device_id}).encode()
        self.stub(validator, "lan")
        for status, encoding, reason in ((503, "gzip", "HTTP 503"), (302, "", "HTTP 302"),
                                         (200, "gzip", "invalid gzip"), (200, "", "missing setup wizard")):
            with self.subTest(status=status, encoding=encoding), self.session([None, SETUP]), \
                    patch("builtins.input", return_value=""), \
                    self.http(self.response(info), self.response(b"error", encoding, status)), \
                    self.assertRaisesRegex(Missing, reason):
                validator.exercise(CFG, "hotspot", False, self.report)
            self.assertEqual(status, self.report.data["http"][-1]["status"])

    def results_for_run(self):
        folder, = self.results.iterdir()
        return folder, json.loads((folder / "report.json").read_text()), (folder / "validation.log").read_text()

    def test_check_creates_private_timestamped_report_without_uart(self):
        self.preflight()
        port = self.stub(validator, "uart_port")
        self.assertEqual(0, validator.main(["--check"]))
        port.assert_not_called()
        folder, data, log = self.results_for_run()
        self.assertEqual(0o700, folder.stat().st_mode & 0o777)
        self.assertEqual({"validation.log", "report.json"}, {p.name for p in folder.iterdir()})
        for file in folder.iterdir():
            self.assertEqual(0o600, file.stat().st_mode & 0o777)
        self.assertEqual("passed", data["status"])
        self.assertEqual("check", data["mode"])
        self.assertEqual("preflight", data["selection"])
        self.assertFalse(data["uart"]["requested"])
        self.assertGreaterEqual(data["duration_s"], 0)
        self.assertIn(data["cases"][0]["name"], log)
        self.assertIn("PASS", log)
        self.assertRegex(log, r"^\d{4}-\d\d-\d\dT")

    def test_redacted_failed_run_records_cleanup_and_duration(self):
        self.preflight()
        self.stub(validator, "exercise", side_effect=ValueError(CFG.wifi_password))
        self.assertEqual(1, validator.main(["--live", "--case", "monitor"]))
        _, data, log = self.results_for_run()
        case = data["cases"][-1]
        self.assertEqual(("monitor", "failed", "verified"), (case["name"], case["status"], case["restoration"]))
        self.assertGreaterEqual(case["duration_s"], 0)
        self.assertIn("ValueError", data["error"])
        self.assertIn("FAIL", log)
        self.assertNotIn(CFG.wifi_password, log + json.dumps(data))

    def test_session_error_survives_simultaneous_cleanup_failure(self):
        self.preflight()
        self.stub(validator, "exercise", side_effect=Missing("bad response"))
        self.stub(validator, "check_restoration", side_effect=Missing("cleanup failed"))
        self.assertEqual(1, validator.main(["--live", "--case", "monitor"]))
        _, data, _ = self.results_for_run()
        self.assertEqual("bad response", data["cases"][-1]["session_error"])
        self.assertEqual("unverified", data["cases"][-1]["restoration"])
        self.assertEqual("cleanup failed", data["error"])

    def test_operator_interrupt_persists_cancelled_verdict(self):
        self.preflight()
        self.stub(validator, "exercise", side_effect=KeyboardInterrupt)
        self.assertEqual(2, validator.main(["--live", "--case", "monitor"]))
        _, data, log = self.results_for_run()
        self.assertEqual("cancelled", data["status"])
        self.assertEqual("verified", data["cases"][-1]["restoration"])
        self.assertIn("CANCELLED", log)

    def test_unwritable_results_fail_before_using_service(self):
        self.stub(validator.os, "geteuid", return_value=1001)
        self.stub(validator, "private_file", side_effect=PermissionError(CFG.wifi_password))
        self.assertEqual(1, validator.main(["--check"]))
        self.connect.assert_not_called()
        self.assertNotIn(CFG.wifi_password, self.out.getvalue())

    def test_uart_requires_live_and_explicit_or_configured_port(self):
        with self.assertRaises(SystemExit):
            validator.main(["--check", "--uart"])
        self.preflight()
        exercise = self.stub(validator, "exercise")
        self.assertEqual(1, validator.main(["--live", "--case", "monitor", "--uart"]))
        exercise.assert_not_called()
        self.assertIn("uart_port", self.out.getvalue())
        with patch.object(os, "open") as opened, self.assertRaises(Missing), validator.uart_port("/dev/ttyS7"):
            self.fail("unexpected port")
        opened.assert_not_called()

    def test_uart_uses_passive_115200_and_restores_tty_on_error(self):
        # Use an actual pseudo-terminal for settings, mocking just the USB control line ioctl.
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        before = termios.tcgetattr(slave)
        fd = os.dup(slave)
        with patch.object(os, "open", return_value=fd) as opened, \
                patch.object(validator.fcntl, "ioctl") as ioctl, self.assertRaises(KeyboardInterrupt), \
                validator.uart_port("/dev/ttyUSB7") as port:
            settings = termios.tcgetattr(port)
            self.assertEqual([termios.B115200] * 2, settings[4:6])
            self.assertEqual(0, settings[3])
            self.assertEqual(os.O_RDONLY, opened.call_args.args[1] & os.O_ACCMODE)
            raise KeyboardInterrupt
        ioctl.assert_called_once_with(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS))
        self.assertEqual(before, termios.tcgetattr(slave))
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_uart_busy_fails_before_changing_settings_and_closes_descriptor(self):
        with patch.object(os, "open", return_value=123), patch.object(os, "close") as close, \
                patch.object(validator.fcntl, "flock", side_effect=BlockingIOError), \
                patch.object(validator.fcntl, "ioctl") as control, self.assertRaisesRegex(Missing, "UART"), \
                validator.uart_port("/dev/ttyUSB7"):
            self.fail("busy UART accepted")
        close.assert_called_once_with(123)
        control.assert_not_called()

    def uart_pipe(self, message):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        if message is None:
            os.close(writer)
        else:
            self.addCleanup(os.close, writer)
            os.write(writer, message)
        return self.stub(validator, "uart_port", return_value=nullcontext(reader))

    def test_opt_in_uart_preserves_bytes_separately_and_stops_on_failure(self):
        self.preflight()
        private = b"private-serial-data\xff\r\npartial"
        port = self.uart_pipe(private)
        self.stub(validator, "exercise", side_effect=Missing("test failure"))
        self.assertEqual(1, validator.main(["--live", "--case", "monitor", "--uart", "/dev/ttyUSB7"]))
        port.assert_called_once_with("/dev/ttyUSB7")
        folder, data, log = self.results_for_run()
        uart = folder / "uart.log"
        self.assertEqual(0o600, uart.stat().st_mode & 0o777)
        with uart.open("rb") as capture:
            self.assertEqual(private, capture.read())
        self.assertNotIn("private-serial-data", log + json.dumps(data) + self.out.getvalue())
        self.assertEqual(len(private), data["uart"]["bytes"])
        self.assertEqual("verified", data["cases"][-1]["restoration"])
        self.assertFalse(any(t.name == "bench-uart" for t in validator.threading.enumerate()))

    def test_uart_success_includes_case_scoped_http_diagnostics(self):
        self.preflight()
        self.stub(validator.sys.stdin, "isatty", return_value=True)
        self.uart_pipe(b"serial test data\n")
        self.stub(validator, "lan")
        client = self.connect.return_value

        def session(_cfg, _case, _automatic, report):
            info = json.dumps({"DEVICE_ADDR": CFG.mac, "DEVICE_ID": CFG.device_id}).encode()
            html = gzip.compress(b"<title>Ruuvi Gateway Setup Wizard</title>")
            client.call.side_effect = [True, LEASE]
            client.scan.side_effect = [None, SETUP, None, None]
            client.join.return_value = LEASE
            with patch("builtins.input", return_value=""), self.http(self.response(info), self.response(html, "gzip")):
                validator.hotspot(client, CFG, False, report)

        self.stub(validator, "exercise", side_effect=session)
        self.assertEqual(0, validator.main(["--live", "--case", "hotspot", "--uart", "/dev/ttyUSB7"]))
        _, data, log = self.results_for_run()
        self.assertEqual("passed", data["status"])
        self.assertEqual("verified", data["cases"][-1]["restoration"])
        self.assertEqual("hotspot", data["http"][-1]["case"])
        self.assertEqual("gzip", data["http"][-1]["encoding"])
        self.assertIn("status=200 encoding=gzip", log)
        self.assertNotIn("serial test data", log + json.dumps(data))

    def test_uart_capture_size_limit_prevents_further_cases(self):
        self.preflight()
        self.uart_pipe(b"oversized")
        self.stub(validator, "MAX_UART_BYTES", new=4)
        exercise = self.stub(validator, "exercise")
        self.assertEqual(1, validator.main(["--live", "--case", "monitor", "--uart", "/dev/ttyUSB7"]))
        exercise.assert_not_called()
        self.assertIn("size limit", self.out.getvalue())

    def test_uart_detects_reset_on_open_before_radio_takeover(self):
        self.preflight()
        self.stub(validator, "configuration", return_value=replace(CFG, port="/dev/ttyUSB8"))
        port = self.uart_pipe(b"rst:0x1 (POWERON_RESET)\r\n")
        exercise = self.stub(validator, "exercise")
        self.assertEqual(1, validator.main(["--live", "--case", "monitor", "--uart"]))
        port.assert_called_once_with("/dev/ttyUSB8")
        exercise.assert_not_called()
        _, data, _ = self.results_for_run()
        self.assertTrue(data["uart"]["restart_seen"])

    def test_uart_disconnect_cannot_pass(self):
        self.preflight()
        self.uart_pipe(None)
        exercise = self.stub(validator, "exercise")
        self.assertEqual(1, validator.main(["--live", "--case", "monitor", "--uart", "/dev/ttyUSB7"]))
        exercise.assert_not_called()
        self.assertIn("UART disconnected", self.out.getvalue())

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
