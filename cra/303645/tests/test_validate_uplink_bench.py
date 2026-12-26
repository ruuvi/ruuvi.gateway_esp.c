"""Offline operator, LAN verification and recovery tests for validate_uplink_bench."""

from __future__ import annotations

import io
import json
import socket
import stat
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import requests

import uplink_bench
import uplink_radio
import validate_uplink_bench as validator
from lib import bench_service
from lib.bench_service import RadioCleanupError, RadioTarget, Route
from lib.errors import InvalidSetup
from lib.gateway import GatewayCfgLanAuthType
from lib.models import DutConfig
from test_support.fake_gateway import FakeResponse, env_text
from test_support.uplink_gateway import BenchGateway, BenchSession, SetupAdapter

CONFIG: DutConfig = DutConfig("00:11:22:33:44:55:66:77", "AA:BB:CC:DD:EE:FF", "gateway.local",
                              wifi_ssid="Test:AP", wifi_password="test_SECRET")
TARGET: RadioTarget = RadioTarget("test0", "192.0.2.10", Route("eth0", "192.0.2.20"), ifindex=7)
WIFI_IP: str = "192.0.2.12"
REFERENCE: str = "02:00:00:00:00:04"
HOTSPOT: str = "02:00:00:00:00:02"


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        stack: ExitStack = ExitStack()
        self.addCleanup(stack.close)
        self.temp: Path = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root: Path = self.temp / "worktree"
        self.directory: Path = self.root / "cra/303645/tests"
        self.logs: Path = self.directory / "logs"
        self.env: Path = self.directory / ".env"
        self.settings: Path = self.root / "integration_tests/.test_results/secrets.json"
        self.directory.mkdir(parents=True)
        self.settings.parent.mkdir(parents=True)
        self.env.write_text(env_text(CONFIG) + "wifi_ssid=Test:AP\nwifi_password=test_SECRET\n", encoding="utf-8")
        self.settings.write_text('{"wifi_adapter":"test0","private":"settings_SECRET"}', encoding="utf-8")
        self.gateway: BenchGateway = BenchGateway(CONFIG, validator.DEFAULTS + ("mqtt_data_format", "remote_cfg_use"))
        self.messages: list[str] = []
        self.prompt: mock.Mock = mock.Mock(return_value="SWITCH")
        self.uid: mock.Mock = stack.enter_context(mock.patch.object(validator.os, "geteuid", return_value=1001))
        self.terminal: mock.Mock = stack.enter_context(mock.patch.object(validator.sys, "stdin"))
        self.terminal.isatty.return_value = True
        self.terminal.readline.side_effect = self.confirm
        clock: mock.Mock = mock.Mock()
        clock.monotonic.side_effect = range(1000)
        stack.enter_context(mock.patch.object(uplink_bench, "time", clock))
        stack.enter_context(mock.patch.object(uplink_radio, "time", clock))
        stack.enter_context(mock.patch.object(requests.Session, "send", side_effect=AssertionError("real HTTP")))
        stack.enter_context(mock.patch.object(bench_service, "system_resolver",
                                             return_value=[(None, None, None, None, (TARGET.address, 0))]))
        self.ifindex: mock.Mock = stack.enter_context(mock.patch.object(socket, "if_nametoindex", return_value=7))
        self.route: mock.Mock = stack.enter_context(mock.patch.object(bench_service, "_route", return_value=TARGET.route))
        self.station: mock.Mock = stack.enter_context(mock.patch.object(validator, "station_verifier"))
        self.check: mock.Mock = stack.enter_context(mock.patch.object(validator, "check_connection"))
        self.policy: mock.MagicMock = stack.enter_context(mock.patch.object(validator, "bench_connection"))
        self.ethernet: mock.Mock = stack.enter_context(mock.patch.object(
            validator.BenchLan, "target", return_value=self.gateway.info["ETHERNET_MAC"],
        ))
        self.neighbors: Any = [{"dst": WIFI_IP, "lladdr": self.gateway.info["WIFI_MAC"], "state": ["REACHABLE"]}]
        stack.enter_context(mock.patch.object(uplink_radio.ServiceStation, "check_tools"))
        self.host: mock.Mock = stack.enter_context(mock.patch.object(uplink_radio.ServiceStation, "command",
                                                                   side_effect=self.command))
        discovery: mock.MagicMock = stack.enter_context(mock.patch.object(uplink_radio, "bench_connection"))
        self.client: mock.Mock = discovery.return_value.__enter__.return_value
        self.client.terminal_error = None
        self.client.request.return_value = TARGET.adapter
        self.reserve: mock.MagicMock = stack.enter_context(mock.patch.object(uplink_radio, "open_radio"))
        self.visit: mock.MagicMock = self.reserve.return_value
        self.radio: mock.MagicMock = self.visit.__enter__.return_value
        self.radio.adapter = TARGET.adapter
        self.radio.target = TARGET
        self.radio.lease = "10.10.0.2"
        self.radio.client.terminal_error = None
        self.radio.bind.side_effect = self.bind
        self.radio.scan.side_effect = self.observe

    def command(self, *args: str, timeout: int = 10) -> str:
        self.assertGreater(timeout, 0)
        if args[0] == "ip":
            self.assertEqual(("ip", "-j", "-4", "neigh", "show", "to", WIFI_IP, "dev", "eth0"), args)
            return json.dumps(self.neighbors)
        if args[-1] == "status":
            return "test0:wifi:disconnected"
        if args[-1] == "no":
            return f"2422 MHz:{REFERENCE}:85:Test:AP"
        return "enabled"

    def confirm(self) -> str:
        self.assertEqual(self.visit.__enter__.call_count, self.visit.__exit__.call_count)
        self.gateway.hotspot_open = True
        return "\n"

    @staticmethod
    def bind(session: requests.Session) -> None:
        session.mount("http://", SetupAdapter(TARGET.adapter))

    def observe(self, seconds: float, *, channel: int | None = None) -> str | None:
        self.assertGreater(seconds, 0)
        self.radio.frequency = 2422 if self.gateway.wifi else 2412
        if self.gateway.hotspot_open and channel in (None, self.radio.frequency):
            return HOTSPOT
        return None

    def execute(self, *args: str) -> int:
        return validator.main(list(args), directory=self.directory, output=self.messages.append, prompt=self.prompt,
                              session_factory=lambda: BenchSession(self.gateway))

    def summary(self) -> str:
        files: list[Path] = list(self.logs.glob("uplink-*/summary_*.log"))
        self.assertEqual(1, len(files))
        return files[0].read_text(encoding="utf-8")

    def check_cleanup(self) -> None:
        self.station.assert_called_once_with(CONFIG, TARGET)
        self.station.return_value.assert_called_once_with()
        self.assertEqual(mock.call(TARGET.address), self.route.call_args)
        self.assertEqual(2, self.check.call_count)
        self.assertEqual(self.visit.__enter__.call_count, self.visit.__exit__.call_count)

    def test_explicit_exclusive_modes_required(self) -> None:
        args: list[str]
        for args in ([], ["--li"], ["--live", "--check"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaisesRegex(SystemExit, "^2$"):
                self.execute(*args)
        self.assertFalse(self.logs.exists())
        self.check.assert_not_called()

    def test_root_and_noninteractive_terminal_rejected_before_settings(self) -> None:
        self.uid.return_value = 0
        self.assertEqual(2, self.execute("--check"))
        self.uid.return_value = 1001
        self.terminal.isatty.return_value = False
        self.assertEqual(2, self.execute("--live"))
        self.assertFalse(self.logs.exists())
        self.check.assert_not_called()

    def test_missing_checkout_does_not_fall_back_to_local_settings(self) -> None:
        self.assertEqual(2, self.execute("--live", "--settings-from", str(self.temp / "missing")))
        self.assertIn("--settings-from", self.summary())
        self.check.assert_not_called()

    def test_invalid_or_incomplete_identity_and_wifi_settings_stop_before_service(self) -> None:
        text: str
        for text in (
            "unknown_SECRET=1\n", env_text(CONFIG), env_text(CONFIG) + "wifi_ssid=" + "x" * 32 + "\nwifi_password=12345678",
            env_text(replace(CONFIG, gw_mac="00:00:00:00:00:00")) + "wifi_ssid=lab\nwifi_password=12345678",
        ):
            self.env.write_text(text, encoding="utf-8")
            self.assertEqual(2, self.execute("--live"))
        self.assertNotIn("unknown_SECRET", str(self.messages))
        self.check.assert_not_called()
        self.prompt.assert_not_called()

    def test_check_verifies_two_observations_and_unchanged_ethernet_without_switch(self) -> None:
        self.assertEqual(0, self.execute("--check"), self.messages)
        self.assertEqual(["PASS  Uplink preflight complete"], self.messages[-1:])
        self.policy.assert_called_once_with(assessment=CONFIG.gw_mac)
        self.policy.return_value.__enter__.return_value.confirm.assert_called_once_with("close")
        self.assertEqual([mock.call("refresh"), mock.call("close")], self.client.confirm.call_args_list)
        self.reserve.assert_called_once_with(self.settings, CONFIG, TARGET.route.source,
                                             target=TARGET, reference=(REFERENCE, 2422))
        self.assertEqual(2, self.radio.scan.call_count)
        self.radio.join.assert_not_called()
        self.prompt.assert_not_called()
        self.terminal.readline.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertFalse(self.gateway.wifi)
        self.assertEqual(4, self.gateway.lan_calls.count(("GET", TARGET.address, "/ruuvi.json")))
        self.assertEqual(2, self.gateway.lan_calls.count(("GET", TARGET.address, "/status.json")))
        self.assertIn("OVERALL VERDICT: PASS", self.summary())
        self.check_cleanup()

    def test_other_checkout_supplies_only_settings_for_every_reservation(self) -> None:
        other: Path = self.temp / "settings"
        self.root.rename(other)
        self.directory.mkdir(parents=True)
        original: Path = uplink_radio.SETTINGS
        source: Path = other / self.settings.relative_to(self.root)
        before: bytes = source.read_bytes()
        self.assertEqual(0, self.execute("--settings-from", str(other), "--live"), self.messages)
        self.assertEqual(3 * [mock.call(source, CONFIG, TARGET.route.source, target=TARGET, reference=(REFERENCE, 2422))],
                         self.reserve.call_args_list)
        self.assertEqual(original, uplink_radio.SETTINGS)
        self.assertEqual(before, source.read_bytes())
        self.assertFalse((other / "cra/303645/tests/logs").exists())
        self.assertFalse(self.env.exists())
        self.assertIn("OVERALL VERDICT: PASS", self.summary())
        self.check_cleanup()

    def test_live_switches_channel_and_verifies_both_links_and_recovery(self) -> None:
        self.assertEqual(0, self.execute("--live"), self.messages)
        self.prompt.assert_called_once()
        self.assertIn("SWITCH", self.prompt.call_args.args[0])
        self.assertEqual(2, self.terminal.readline.call_count)
        self.assertEqual({"ssid": CONFIG.wifi_ssid, "password": CONFIG.wifi_password}, self.gateway.payload)
        self.assertEqual({"ssid": CONFIG.wifi_ssid}, self.gateway.fields["wifi_sta_config"])
        self.assertFalse(self.gateway.wifi)
        self.assertFalse(self.gateway.hotspot_open)
        self.assertEqual(2, self.gateway.lan_calls.count(("GET", WIFI_IP, "/ruuvi.json")))
        self.assertEqual(1, self.gateway.lan_calls.count(("GET", WIFI_IP, "/status.json")))
        self.assertIn("PASS  Verified Wi-Fi identity, configuration and status", self.messages)
        self.assertIn("Ethernet recovery: PASS", self.messages)
        self.assertIn("Host radio restoration: PASS", self.messages)
        self.assertEqual("PASS  Uplink validation complete", self.messages[-1])
        self.check_cleanup()

    def test_live_reuses_matching_saved_profile_without_provisioning(self) -> None:
        self.gateway.fields["wifi_sta_config"] = {"ssid": CONFIG.wifi_ssid}
        self.assertEqual(0, self.execute("--live"), self.messages)
        self.assertIsNone(self.gateway.payload)
        self.assertNotIn(("GET", "/auth"), self.gateway.hotspot_calls)
        self.assertFalse(self.gateway.wifi)
        self.check_cleanup()

    def test_logs_and_snapshots_are_private_and_summary_omits_bodies_and_secrets(self) -> None:
        self.assertEqual(0, self.execute("--live"), self.messages)
        summary: str = self.summary()
        self.assertIn("HTTP response 401", summary)
        self.assertIn("Ethernet recovery: PASS", summary)
        self.assertIn("Host radio restoration: PASS", summary)
        self.assertNotIn(CONFIG.gw_id, summary)
        self.assertNotIn("wifi_sta_config", summary)
        self.assertNotIn(self.gateway.shared_key.hex(), summary)
        self.assertTrue(list(self.logs.glob("uplink-*/radio-*/baseline.json")))
        self.assertTrue(list(self.logs.glob("uplink-*/radio-*/restored.json")))
        entry: Path
        for entry in self.logs.rglob("*"):
            self.assertEqual(0o700 if entry.is_dir() else 0o600, stat.S_IMODE(entry.stat().st_mode))
            if entry.is_file():
                self.assertNotIn("test_SECRET", entry.read_text(encoding="utf-8"))
                self.assertNotIn("settings_SECRET", entry.read_text(encoding="utf-8"))
        self.assertNotIn("test_SECRET", str(self.messages))

    def test_switch_requires_exact_confirmation_before_reserving(self) -> None:
        self.prompt.return_value = "switch"
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("Cancelled before switching", self.summary())
        self.reserve.assert_not_called()
        self.terminal.readline.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)
        self.check_cleanup()

    def test_interrupted_authorization_still_checks_host(self) -> None:
        self.prompt.side_effect = KeyboardInterrupt
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("Operator cancelled", self.summary())
        self.reserve.assert_not_called()
        self.check_cleanup()

    def test_closed_input_at_configure_does_not_touch_hotspot(self) -> None:
        self.terminal.readline.side_effect = [""]
        self.assertEqual(2, self.execute("--live"))
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertIn("Ethernet recovery: NOT RUN", self.messages)
        self.check_cleanup()

    def test_full_service_policy_required_before_contacting_gateway(self) -> None:
        self.policy.side_effect = InvalidSetup("private_SECRET")
        self.assertEqual(2, self.execute("--check"))
        self.assertNotIn("private_SECRET", self.summary() + str(self.messages))
        self.assertFalse(self.gateway.lan_calls)
        self.station.assert_not_called()

    def test_routed_gateway_stops_before_contact_or_reservation(self) -> None:
        self.route.return_value = replace(TARGET.route, gateway="192.0.2.1")
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("directly connected", self.summary())
        self.assertFalse(self.gateway.lan_calls)
        self.prompt.assert_not_called()
        self.reserve.assert_not_called()

    def test_changed_route_before_discovery_stops_before_lan_or_reference_refresh(self) -> None:
        self.route.side_effect = [TARGET.route, replace(TARGET.route, interface="other"), TARGET.route]
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("Initial radio target changed", self.summary())
        self.assertFalse(self.gateway.lan_calls)
        self.client.request.assert_not_called()
        self.check_cleanup()

    def test_open_gateway_refused_before_login(self) -> None:
        self.gateway.mode = GatewayCfgLanAuthType.ALLOW
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual([("GET", TARGET.address, "/auth")], self.gateway.lan_calls)
        self.assertIn("default LAN login", self.summary())
        self.prompt.assert_not_called()
        self.check_cleanup()

    def test_unreadable_configuration_stops_before_authorization(self) -> None:
        with mock.patch.object(self.gateway, "_config_response", return_value=FakeResponse(503)):
            self.assertEqual(2, self.execute("--live"))
        self.assertIn("Cannot read Gateway configuration", self.summary())
        self.prompt.assert_not_called()
        self.check_cleanup()

    def test_wrong_gateway_mac_stops_before_default_checks_or_authorization(self) -> None:
        self.gateway.mac = "11:22:33:44:55:66"
        self.gateway.fields["mqtt_prefix"] = "custom"
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("nRF52 MAC differs", self.summary())
        self.prompt.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)
        self.check_cleanup()

    def test_rejected_login_stops_before_config_and_radio(self) -> None:
        self.gateway.login_status = 403
        self.assertEqual(2, self.execute("--live"))
        self.assertNotIn(("GET", TARGET.address, "/ruuvi.json"), self.gateway.lan_calls)
        self.reserve.assert_not_called()
        self.prompt.assert_not_called()
        self.check_cleanup()

    def test_nondefault_fields_and_static_ethernet_stop_before_authorization(self) -> None:
        original: dict[str, Any] = self.gateway.fields.copy()
        changes: dict[str, Any]
        for changes in ({"mqtt_prefix": "custom"}, {"scan_default": 1}, {"eth_dhcp": False},
                        {"wifi_sta_config": {"ssid": "another"}}):
            self.gateway.fields = {**original, **changes}
            self.assertEqual(2, self.execute("--live"))
        self.prompt.assert_not_called()
        self.reserve.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)

    def test_dhcp_with_dormant_dns_is_rejected_in_both_modes_without_logging_the_value(self) -> None:
        self.gateway.fields["eth_dns1"] = "192.0.2.77"
        mode: str
        for mode in ("--check", "--live"):
            with self.subTest(mode=mode):
                self.messages.clear()
                self.assertEqual(2, self.execute(mode))
                self.assertIn("eth_dns1", str(self.messages))
                self.assertNotIn("192.0.2.77", str(self.messages))
        self.client.request.assert_not_called()
        self.prompt.assert_not_called()
        self.reserve.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)

    def test_adapter_replacement_during_wifi_handoff_stops_before_any_recovery_writes(self) -> None:
        def replace_after_release(*_args: object) -> None:
            if self.gateway.wifi:
                self.ifindex.return_value = 8

        self.visit.__exit__.side_effect = replace_after_release
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("USB adapter changed", self.summary())
        self.assertIn("Host radio restoration: ERROR", self.messages)
        self.assertIn("Ethernet recovery: ERROR", self.messages)
        self.assertEqual(2, self.reserve.call_count)
        self.terminal.readline.assert_called_once()
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.check_cleanup()

    def test_remote_configuration_is_rejected_before_authorization_in_both_modes(self) -> None:
        self.gateway.fields["remote_cfg_use"] = True
        mode: str
        for mode in ("--check", "--live"):
            with self.subTest(mode=mode):
                self.messages.clear()
                self.assertEqual(2, self.execute(mode))
                self.assertIn("remote_cfg_use", str(self.messages))
        self.prompt.assert_not_called()
        self.client.request.assert_not_called()
        self.reserve.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)

    def test_missing_or_non_boolean_remote_configuration_is_not_disabled(self) -> None:
        del self.gateway.fields["remote_cfg_use"]
        self.assertEqual(2, self.execute("--live"))
        self.gateway.fields["remote_cfg_use"] = 0
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("remote_cfg_use", str(self.messages))
        self.prompt.assert_not_called()
        self.reserve.assert_not_called()

    def test_unstable_authenticated_baseline_is_rejected(self) -> None:
        snapshot: dict[str, Any] = {**self.gateway.fields, "gw_mac": CONFIG.gw_mac}
        first: FakeResponse = FakeResponse(200, snapshot)
        second: FakeResponse = FakeResponse(200, {**snapshot, "coordinates": "changed"})
        with mock.patch.object(self.gateway, "_config_response", side_effect=[first, second]):
            self.assertEqual(2, self.execute("--live"))
        self.assertIn("Configuration changed", self.summary())
        self.prompt.assert_not_called()
        self.check_cleanup()

    def test_check_rejects_changed_ethernet_neighbor(self) -> None:
        self.ethernet.side_effect = [self.gateway.info["ETHERNET_MAC"], "02:00:00:00:00:05"]
        self.assertEqual(2, self.execute("--check"))
        self.assertIn("Ethernet identity changed", self.summary())
        self.assertFalse(self.gateway.hotspot_calls)
        self.check_cleanup()

    def test_check_requires_closed_hotspot(self) -> None:
        self.gateway.hotspot_open = True
        self.assertEqual(2, self.execute("--check"))
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        self.radio.join.assert_not_called()
        self.check_cleanup()

    def test_unidentified_hotspot_never_receives_a_write(self) -> None:
        self.gateway.wrong_identity = True
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual([("GET", "/info.json")], self.gateway.hotspot_calls)
        self.assertIn("Ethernet recovery: ERROR", self.messages)
        self.assertIn("Host radio restoration: PASS", self.messages)
        self.check_cleanup()

    def test_wrong_wifi_neighbor_blocks_login_then_recovers_ethernet(self) -> None:
        self.neighbors = [{"dst": WIFI_IP, "lladdr": self.gateway.info["ETHERNET_MAC"]}]
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual([("GET", WIFI_IP, "/auth")], [c for c in self.gateway.lan_calls if c[1] == WIFI_IP])
        self.assertFalse(self.gateway.wifi)
        self.assertIn("Ethernet recovery: PASS", self.messages)
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        self.check_cleanup()

    def test_missing_duplicate_wrong_link_and_failed_wifi_neighbors_block_login(self) -> None:
        valid: dict[str, str] = {"dst": WIFI_IP, "lladdr": self.gateway.info["WIFI_MAC"]}
        rows: Any
        for rows in ([], [valid, valid], [None], [{**valid, "dev": "other"}], [{**valid, "dst": TARGET.address}],
                     [{**valid, "state": ["FAILED"]}], [{**valid, "state": ["INCOMPLETE"]}]):
            self.neighbors = rows
            self.messages.clear()
            self.gateway.lan_calls.clear()
            self.assertEqual(2, self.execute("--live"))
            self.assertIn(("GET", WIFI_IP, "/auth"), self.gateway.lan_calls)
            self.assertNotIn(("POST", WIFI_IP, "/auth"), self.gateway.lan_calls)
            self.assertFalse(self.gateway.wifi)
            self.assertIn("Ethernet recovery: PASS", self.messages)

    def test_lost_switch_reply_fails_validation_even_after_verified_recovery(self) -> None:
        self.gateway.lost = "/connect.json"
        self.assertEqual(2, self.execute("--live"))
        self.assertFalse(self.gateway.wifi)
        self.assertIn("Ethernet recovery: PASS", self.messages)
        self.assertIn("Host radio restoration: PASS", self.messages)
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        self.check_cleanup()

    def test_changed_configuration_requires_manual_recovery_without_disclosing_values(self) -> None:
        def confirm() -> str:
            if self.gateway.wifi:
                self.gateway.fields["eth_dns1"] = "192.0.2.77"
            return self.confirm()

        self.terminal.readline.side_effect = confirm
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual("192.0.2.77", self.gateway.fields["eth_dns1"])
        self.assertEqual([("POST", "/ruuvi.json"), ("GET", "/info.json"), ("GET", "/ruuvi.json")],
                         self.gateway.hotspot_calls[-3:])
        self.assertIn("Ethernet recovery: ERROR", self.messages)
        self.assertIn("Host radio restoration: PASS", self.messages)
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        text: str
        for text in (self.summary(), str(self.messages)):
            self.assertIn("USER ACTION REQUIRED", text)
            self.assertIn("baseline.json", text)
            self.assertIn("manually", text)
            self.assertNotIn("192.0.2.77", text)
        self.check_cleanup()

    def test_changed_dhcp_address_rejects_recovery_before_lan_login(self) -> None:
        with mock.patch.object(validator.UplinkValidator, "wait_connected", side_effect=[WIFI_IP, "192.0.2.55"]):
            self.assertEqual(2, self.execute("--live"))
        self.assertNotIn(("GET", "192.0.2.55", "/auth"), self.gateway.lan_calls)
        self.assertIn("Ethernet address changed", self.summary())
        self.assertIn("Ethernet recovery: ERROR", self.messages)
        self.check_cleanup()

    def test_evidence_failure_does_not_interrupt_recovery_or_pass(self) -> None:
        write: Callable[..., int] = Path.write_text

        def save(path: Path, text: str, *, encoding: str) -> int:
            if path.name == "restored.json":
                raise OSError("private_SECRET")
            return write(path, text, encoding=encoding)

        with mock.patch.object(Path, "write_text", save):
            self.assertEqual(2, self.execute("--live"))
        self.assertFalse(self.gateway.wifi)
        self.assertFalse(self.gateway.hotspot_open)
        self.assertIn("Ethernet recovery: PASS", self.messages)
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        self.assertNotIn("private_SECRET", self.summary() + str(self.messages))
        self.check_cleanup()

    def test_unverified_ethernet_recovery_is_independent_of_radio_cleanup(self) -> None:
        self.gateway.corrupt_recovery = True
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("Ethernet recovery: ERROR", self.messages)
        self.assertIn("Host radio restoration: PASS", self.messages)
        self.assertIn("USER ACTION REQUIRED", self.summary())
        self.check_cleanup()

    def test_unverified_radio_cleanup_blocks_switch_and_sanitizes_error(self) -> None:
        self.visit.__exit__.side_effect = RadioCleanupError("private_SECRET")
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("Host radio restoration: ERROR", self.messages)
        self.assertNotIn("private_SECRET", str(self.messages) + self.summary())
        self.assertFalse(self.gateway.hotspot_calls)
        self.check_cleanup()

    def test_initiating_identity_failure_precedes_all_final_check_errors(self) -> None:
        self.gateway.mac = "11:22:33:44:55:66"
        self.station.return_value.side_effect = InvalidSetup("station_SECRET")
        self.check.side_effect = [None, TimeoutError("service_SECRET")]
        self.assertEqual(2, self.execute("--live"))
        text: str
        for text in (self.summary(), str(self.messages)):
            self.assertLess(text.index("nRF52 MAC differs"), text.index("Host station restoration unverified"))
            self.assertLess(text.index("Host station restoration unverified"),
                            text.index("Fresh service connection unverified"))
            self.assertNotIn("_SECRET", text)
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        self.reserve.assert_not_called()
        self.check_cleanup()

    def test_initial_private_exception_stays_redacted_when_final_check_fails(self) -> None:
        self.host.side_effect = RuntimeError("host_SECRET")
        self.station.return_value.side_effect = InvalidSetup("station_SECRET")
        self.assertEqual(2, self.execute("--check"))
        text: str
        for text in (self.summary(), str(self.messages)):
            self.assertLess(text.index("RuntimeError"), text.index("Host station restoration unverified"))
            self.assertNotIn("_SECRET", text)
        self.check_cleanup()

    def test_failed_station_restoration_still_rechecks_route_and_socket(self) -> None:
        self.station.return_value.side_effect = InvalidSetup("private_SECRET")
        self.assertEqual(2, self.execute("--check"))
        self.assertNotIn("PASS  Uplink preflight complete", self.messages)
        self.assertIn("Host station restoration unverified", self.summary())
        self.assertNotIn("private_SECRET", str(self.messages) + self.summary())
        self.check_cleanup()

    def test_changed_final_lan_route_still_checks_fresh_socket(self) -> None:
        self.station.return_value.side_effect = self.change_route
        self.assertEqual(2, self.execute("--check"))
        self.assertIn("Original LAN route unverified", self.summary())
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        self.check_cleanup()

    def change_route(self) -> None:
        self.route.return_value = replace(TARGET.route, source="192.0.2.21")

    def test_failed_final_service_connection_prevents_pass(self) -> None:
        self.check.side_effect = [None, TimeoutError()]
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("Ethernet recovery: PASS", self.messages)
        self.assertIn("Host radio restoration: PASS", self.messages)
        self.assertNotIn("PASS  Uplink validation complete", self.messages)
        self.assertIn("Fresh service connection unverified", self.summary())
        self.assertIn("OVERALL VERDICT: ERROR", self.summary())
        self.check_cleanup()

    def test_log_creation_failure_prevents_service_access(self) -> None:
        with mock.patch.object(validator.SummaryLog, "create", side_effect=OSError("private_SECRET")):
            self.assertEqual(2, self.execute("--live"))
        self.check.assert_not_called()
        self.assertNotIn("private_SECRET", str(self.messages))


if __name__ == "__main__":
    unittest.main()
