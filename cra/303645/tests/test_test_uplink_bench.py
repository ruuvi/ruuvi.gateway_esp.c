"""Offline tests of the shared bench lifecycle, independent of the live CRA runners."""

from __future__ import annotations

import io
import socket
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import requests

import uplink_bench as uplink
import uplink_radio as station
from lib.bench_service import AssociationFailed, RadioCleanupError, RadioTarget, Route, ScanInterrupted
from lib.errors import GatewayConnectionError, InvalidSetup
from lib.evidence import EvidenceLog, utc_now
from lib.gateway import GatewayApi, GatewayClient, InteractiveAuthResult
from lib.http_api import HttpMethod
from lib.models import DutConfig, ProgressReporter
from test_support.fake_gateway import FakeResponse
from test_support.uplink_gateway import BenchGateway, BenchSession, SetupAdapter

CONFIG: DutConfig = DutConfig("00:11:22:33:44:55:66:77", "AA:BB:CC:DD:EE:FF", "gateway.local",
                              wifi_ssid="Test:AP", wifi_password="test_SECRET")
FIELDS: tuple[str, ...] = (
    "mqtt_data_format", "remote_cfg_use", "scan_default", "scan_coded_phy", "scan_1mbit_phy", "scan_2mbit_phy",
    "scan_channel_37", "scan_channel_38", "scan_channel_39",
)
TARGET: RadioTarget = RadioTarget("test0", "192.0.2.10", Route("eth0", "192.0.2.20"), ifindex=7)
REFERENCE: str = "02:00:00:00:00:04"
HOTSPOT: str = "02:00:00:00:00:02"


class Fixture(uplink.UplinkBench):
    """Use the fake Gateway for LAN verification and record callbacks in place of measurements."""

    def __init__(self, gateway: BenchGateway, log: uplink.RecoveryEvidence) -> None:
        self.gateway: BenchGateway = gateway
        self.events: list[str] = []
        self.messages: list[str] = []
        self.on_wifi: mock.Mock = mock.Mock(return_value=True)
        super().__init__(CONFIG, log, ProgressReporter(self.messages.append, 3), self.announce,
                         lambda: BenchSession(gateway), prefix="uplink-")

    def announce(self, message: str) -> None:
        self.messages.append(message)
        if "PRESS CONFIGURE" in message or "RETRY ETHERNET" in message:
            if self.radio.active is not None:
                raise AssertionError("reservation held during operator prompt")
            self.gateway.hotspot_open = True
            self.events.append("prompt")

    def verify(self, address: str, transport: str, expected: dict[str, Any] | None) -> dict[str, Any]:
        if self.radio.active is not None:
            raise AssertionError("reservation held during LAN callback")
        client: GatewayClient = GatewayClient(replace(CONFIG, gw_hostname=address), self.log,
                                              session_factory=lambda: BenchSession(self.gateway))
        auth: InteractiveAuthResult = client.authenticate_interactive("Admin", CONFIG.gw_id)
        with auth.session:
            response: requests.Response = client.request(auth.session, HttpMethod.GET, GatewayApi.CONFIG)
            snapshot: dict[str, Any] = client.response_json(response, GatewayApi.CONFIG, dict)
            uplink.verify_transport(client, auth.session, snapshot, expected, transport, address, self.log)
        return snapshot

    def ethernet(self, address: str, expected: dict[str, Any] | None = None) -> dict[str, Any]:
        self.events.append("baseline" if expected is None else "restored")
        self.radio.ethernet = "02:00:00:00:00:03"
        return self.verify(address, "Ethernet", expected)

    def scan(self, transport: str, address: str, expected: dict[str, Any]) -> bool:
        self.events.append(transport)
        self.verify(address, transport, expected)
        return transport == "Ethernet" or self.on_wifi()


class UplinkTests(unittest.TestCase):
    def setUp(self) -> None:
        stack: ExitStack = ExitStack()
        self.addCleanup(stack.close)
        directory: Path = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.stream: io.StringIO = io.StringIO()
        self.log: EvidenceLog = EvidenceLog(directory / "fixture.log", self.stream, utc_now())
        self.gateway: BenchGateway = BenchGateway(CONFIG, FIELDS)
        self.bench: Fixture = Fixture(self.gateway, uplink.RecoveryEvidence(self.log))
        self.terminal: mock.Mock = mock.Mock()
        self.terminal.isatty.return_value = True
        self.terminal.readline.side_effect = ["\n", "\n"]
        stack.enter_context(mock.patch.object(uplink.sys, "stdin", self.terminal))
        self.clock: mock.Mock = mock.Mock()
        self.clock.monotonic.side_effect = range(1000)
        stack.enter_context(mock.patch.object(uplink, "time", self.clock))
        stack.enter_context(mock.patch.object(station, "time", self.clock))
        self.which: mock.Mock = stack.enter_context(mock.patch.object(station.shutil, "which", return_value="/fake"))
        self.host: mock.Mock = stack.enter_context(mock.patch.object(self.bench.radio, "command"))
        self.host.side_effect = ["enabled", "enabled", "test0:wifi:disconnected", f"2422 MHz:{REFERENCE}:85:Test:AP"]
        self.ifindex: mock.Mock = stack.enter_context(mock.patch.object(socket, "if_nametoindex", return_value=7))
        self.target: mock.Mock = stack.enter_context(mock.patch.object(station, "radio_target", return_value=TARGET))
        self.discovery: mock.MagicMock = stack.enter_context(mock.patch.object(station, "bench_connection"))
        self.client: mock.Mock = self.discovery.return_value.__enter__.return_value
        self.client.terminal_error = None
        self.client.request.return_value = TARGET.adapter
        self.reserve: mock.MagicMock = stack.enter_context(mock.patch.object(station, "open_radio"))
        self.visit: mock.MagicMock = self.reserve.return_value
        self.radio: mock.MagicMock = self.visit.__enter__.return_value
        self.radio.adapter = TARGET.adapter
        self.radio.target = TARGET
        self.radio.lease = "10.10.0.2"
        self.radio.client.terminal_error = None
        self.radio.bind.side_effect = self.bind
        self.radio.scan.side_effect = self.observe

    @staticmethod
    def bind(session: requests.Session) -> None:
        session.mount("http://", SetupAdapter(TARGET.adapter))

    def observe(self, seconds: float, *, channel: int | None = None) -> str | None:
        self.assertGreater(seconds, 0)
        self.radio.frequency = 2422 if self.gateway.wifi else 2412
        if self.gateway.hotspot_open and channel in (None, self.radio.frequency):
            return HOTSPOT
        return None

    def discover(self) -> None:
        self.bench.discover(TARGET.address, lambda _: TARGET.route.source, lambda: None)

    def run_bench(self) -> bool:
        self.discover()
        result: bool = self.bench.measure_uplinks()
        self.bench.report_recovery()
        self.assertIsNone(self.bench.radio.active)
        self.assertEqual(self.visit.__enter__.call_count, self.visit.__exit__.call_count)
        return result

    def check_restored(self) -> None:
        self.assertTrue(self.gateway.fields["use_eth"])
        self.assertFalse(self.gateway.wifi)
        self.assertFalse(self.gateway.hotspot_open)
        self.assertEqual({"ssid": CONFIG.wifi_ssid}, self.gateway.fields["wifi_sta_config"])
        self.assertEqual("PASS", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])
        self.assertEqual("restored", self.bench.events[-1])

    def test_new_profile_is_provisioned_once_and_service_released_before_each_callback(self) -> None:
        self.assertTrue(self.run_bench(), self.bench.messages)
        self.check_restored()
        self.assertEqual(["baseline", "Ethernet", "prompt", "Wi-Fi", "prompt", "restored"], self.bench.events)
        self.assertEqual({"ssid": CONFIG.wifi_ssid, "password": CONFIG.wifi_password}, self.gateway.payload)
        self.assertNotIn("test_SECRET", self.stream.getvalue())
        self.assertNotIn("test_SECRET", repr(self.bench.messages))
        self.assertNotIn(self.gateway.shared_key.hex(), self.stream.getvalue())
        self.assertEqual(1, self.gateway.hotspot_calls.count(("GET", "/auth")))
        self.assertEqual(2, self.gateway.empty_saves)
        self.assertEqual(3, self.reserve.call_count)
        self.assertEqual([mock.call("nmcli"), mock.call("ip")], self.which.call_args_list)
        self.assertEqual([mock.call("refresh"), mock.call("close")], self.client.confirm.call_args_list)
        self.assertEqual(3 * [mock.call(station.SETTINGS, CONFIG, TARGET.route.source,
                                       target=TARGET, reference=(REFERENCE, 2422))], self.reserve.call_args_list)

    def test_matching_profile_reused_and_static_ethernet_restored(self) -> None:
        self.gateway.fields.update({
            "wifi_sta_config": {"ssid": CONFIG.wifi_ssid}, "eth_dhcp": False,
            "eth_static_ip": TARGET.address, "eth_netmask": "255.255.255.0",
            "eth_gw": "192.0.2.1", "eth_dns1": "192.0.2.2", "eth_dns2": "192.0.2.3",
        })
        self.assertTrue(self.run_bench(), self.bench.messages)
        self.check_restored()
        self.assertIsNone(self.gateway.payload)
        self.assertNotIn(("GET", "/auth"), self.gateway.hotspot_calls)

    def test_dhcp_with_saved_static_fields_stops_before_reference_refresh(self) -> None:
        initial: dict[str, Any] = self.gateway.fields.copy()
        field: str
        for field in ("eth_static_ip", "eth_netmask", "eth_gw", "eth_dns1", "eth_dns2"):
            with self.subTest(field=field):
                self.gateway.fields = {**initial, field: "192.0.2.55"}
                self.host.side_effect = [
                    "enabled", "enabled", "test0:wifi:disconnected", f"2422 MHz:{REFERENCE}:85:Test:AP",
                ]
                with self.assertRaisesRegex(InvalidSetup, field):
                    self.discover()
                self.assertEqual("192.0.2.55", self.gateway.fields[field])
        self.discovery.assert_not_called()
        self.reserve.assert_not_called()
        self.assertEqual([], self.gateway.hotspot_calls)

    def test_dhcp_without_a_complete_ethernet_snapshot_stops_before_switch(self) -> None:
        self.gateway.fields.pop("eth_dns2", None)
        with self.assertRaisesRegex(InvalidSetup, "eth_dns2"):
            self.discover()
        self.discovery.assert_not_called()
        self.reserve.assert_not_called()

    def test_shared_preflight_rejects_each_mqtt_field_that_setup_would_reset(self) -> None:
        # The runner's validate callback is deliberately a no-op.
        field: str
        value: str
        initial: dict[str, Any] = self.gateway.fields.copy()
        for field, value in (("mqtt_data_format", "ruuvi_decoded"), ("mqtt_prefix", "custom/"),
                             ("mqtt_client_id", "custom-client")):
            with self.subTest(field=field):
                self.gateway.fields = {**initial, field: value}
                self.host.side_effect = [
                    "enabled", "enabled", "test0:wifi:disconnected", f"2422 MHz:{REFERENCE}:85:Test:AP",
                ]
                with self.assertRaisesRegex(InvalidSetup, field):
                    self.discover()
                self.assertEqual(value, self.gateway.fields[field])
        self.discovery.assert_not_called()
        self.reserve.assert_not_called()
        self.assertEqual([], self.gateway.hotspot_calls)

    def test_missing_mqtt_field_stops_shared_preflight(self) -> None:
        del self.gateway.fields["mqtt_client_id"]
        with self.assertRaisesRegex(InvalidSetup, "mqtt_client_id"):
            self.discover()
        self.discovery.assert_not_called()
        self.reserve.assert_not_called()

    def test_remote_configuration_stops_shared_preflight_before_station_use(self) -> None:
        self.gateway.fields["remote_cfg_use"] = True
        with self.assertRaisesRegex(InvalidSetup, "remote_cfg_use"):
            self.discover()
        self.discovery.assert_not_called()
        self.reserve.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)

    def test_different_saved_profile_stops_before_opening_radio(self) -> None:
        self.gateway.fields["wifi_sta_config"] = {"ssid": "unrelated"}
        with self.assertRaisesRegex(InvalidSetup, "empty or matching"):
            self.discover()
        self.discovery.assert_not_called()
        self.reserve.assert_not_called()

    def test_missing_or_busy_adapter_has_no_substitute(self) -> None:
        self.host.side_effect = ["enabled", "enabled", "test0:wifi:connected\nother0:wifi:disconnected"]
        with self.assertRaisesRegex(InvalidSetup, "disconnected"):
            self.discover()
        self.assertEqual([], self.bench.events)
        self.reserve.assert_not_called()

    def test_unexpected_lan_route_fails_before_access(self) -> None:
        self.target.return_value = replace(TARGET, route=Route("test0", TARGET.route.source))
        with self.assertRaisesRegex(InvalidSetup, "wired route"):
            self.discover()
        self.assertEqual([], self.gateway.lan_calls)
        self.discovery.assert_not_called()

    def test_refresh_rejection_closes_without_takeover(self) -> None:
        self.client.request.return_value = "other0"
        with self.assertRaisesRegex(InvalidSetup, "discovery adapter"):
            self.discover()
        self.client.confirm.assert_called_once_with("close")
        self.reserve.assert_not_called()

    def test_replacement_during_reference_reservation_closes_without_refresh(self) -> None:
        def replace_adapter(_operation: str, **_fields: str) -> str:
            self.ifindex.return_value = 8
            return TARGET.adapter

        self.client.request.side_effect = replace_adapter
        with self.assertRaisesRegex(InvalidSetup, "adapter"):
            self.discover()
        self.client.confirm.assert_called_once_with("close")
        self.reserve.assert_not_called()

    def test_same_name_replacement_between_visits_never_reaches_setup(self) -> None:
        def replace_at_prompt() -> str:
            self.ifindex.return_value = 8
            return "\n"

        self.terminal.readline.side_effect = replace_at_prompt
        self.assertFalse(self.run_bench())
        self.reserve.assert_called_once()
        self.visit.__exit__.assert_called_once()
        self.radio.join.assert_not_called()
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertEqual("ERROR", self.bench.results["Host radio restoration"])

    def test_replaced_station_blocks_ethernet_recovery_on_a_different_adapter(self) -> None:
        def replace_on_wifi() -> bool:
            self.ifindex.return_value = 8
            return True

        self.bench.on_wifi.side_effect = replace_on_wifi
        self.assertFalse(self.run_bench())
        self.assertEqual(2, self.reserve.call_count)
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("ERROR", self.bench.results["Host radio restoration"])

    def test_changed_adapter_fails_before_join_and_releases(self) -> None:
        self.radio.adapter = "other0"
        self.assertFalse(self.run_bench())
        self.radio.join.assert_not_called()
        self.assertEqual([], self.gateway.hotspot_calls)
        self.visit.__exit__.assert_called_once()

    def test_identity_mismatch_prevents_all_setup_writes(self) -> None:
        self.gateway.wrong_identity = True
        self.assertFalse(self.run_bench())
        self.assertEqual([("GET", "/info.json")], self.gateway.hotspot_calls)
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_wrong_ethernet_identity_blocks_writes(self) -> None:
        self.gateway.info["ETHERNET_MAC"] = "02:00:00:00:00:08"
        self.assertFalse(self.run_bench())
        self.assertEqual([("GET", "/info.json")], self.gateway.hotspot_calls)

    def test_wrong_recovery_identity_prevents_recovery_writes(self) -> None:
        self.bench.on_wifi.side_effect = self.change_identity
        self.assertFalse(self.run_bench())
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)

    def change_identity(self) -> bool:
        self.gateway.wrong_identity = True
        return True

    def test_cancel_at_prompt_leaves_radio_available_for_fresh_visit(self) -> None:
        self.terminal.readline.side_effect = KeyboardInterrupt
        self.assertFalse(self.run_bench())
        self.assertEqual("NOT RUN", self.bench.results["Ethernet recovery"])
        self.assertEqual([], self.gateway.hotspot_calls)
        self.terminal.readline.side_effect = ["\n", "\n"]
        self.gateway.hotspot_open = False
        self.assertTrue(self.bench.measure_uplinks(), self.bench.messages)
        self.check_restored()

    def test_changed_dhcp_dns_during_wifi_is_preserved_before_disconnect(self) -> None:
        def change_dns() -> bool:
            self.gateway.fields["eth_dns1"] = "192.0.2.77"
            return True

        self.bench.on_wifi.side_effect = change_dns
        self.assertFalse(self.run_bench())
        self.assertEqual("192.0.2.77", self.gateway.fields["eth_dns1"])
        self.assertTrue(self.gateway.wifi)
        self.assertEqual([("POST", "/ruuvi.json"), ("GET", "/info.json"), ("GET", "/ruuvi.json")],
                         self.gateway.hotspot_calls[-3:])
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])
        self.assertIn("manually", self.bench.recovery or "")

    def test_opening_setup_does_not_authorize_an_unrequested_wifi_switch(self) -> None:
        self.discover()
        initial: dict[str, Any] = self.gateway.fields.copy()
        wifi: bool
        for wifi in (False, True):
            with self.subTest(wifi=wifi):
                self.gateway.fields = initial.copy()
                self.gateway.hotspot_calls.clear()
                with self.bench.radio.dedicated(), self.assertRaisesRegex(InvalidSetup, "configuration"), \
                        self.bench.setup(wifi=wifi):
                    self.gateway.fields.update({"use_eth": False, "wifi_sta_config": {"ssid": CONFIG.wifi_ssid}})
                self.assertEqual([("GET", "/info.json"), ("GET", "/ruuvi.json")] * 2, self.gateway.hotspot_calls)
                self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
                self.assertIn("USER ACTION REQUIRED", self.bench.recovery or "")

    def test_recovery_rechecks_configuration_after_disconnect_before_posting(self) -> None:
        respond: Callable[[requests.PreparedRequest], FakeResponse] = self.gateway.setup_response

        def change_during_disconnect(request: requests.PreparedRequest) -> FakeResponse:
            response: FakeResponse = respond(request)
            if request.method == "DELETE":
                self.gateway.fields["eth_dns2"] = "192.0.2.78"
            return response

        with mock.patch.object(self.gateway, "setup_response", side_effect=change_during_disconnect):
            self.assertFalse(self.run_bench())
        self.assertEqual([("GET", "/ruuvi.json"), ("DELETE", "/connect.json"), ("GET", "/ruuvi.json")],
                         self.gateway.hotspot_calls[-3:])
        self.assertEqual("192.0.2.78", self.gateway.fields["eth_dns2"])
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_recovery_read_reconnects_and_checks_the_new_snapshot_before_disconnect(self) -> None:
        respond: Callable[[requests.PreparedRequest], FakeResponse] = self.gateway.setup_response
        failures: int = 0

        def interrupt_read(request: requests.PreparedRequest) -> FakeResponse:
            nonlocal failures
            response: FakeResponse = respond(request)
            if ("Wi-Fi" in self.bench.events and self.gateway.hotspot_calls[-1] == ("GET", "/ruuvi.json")
                    and failures < 3):
                failures += 1
                self.gateway.fields["eth_dhcp"] = 1
                raise requests.Timeout("lost configuration reply")
            return response

        with mock.patch.object(self.gateway, "setup_response", side_effect=interrupt_read):
            self.assertFalse(self.run_bench())
        self.assertEqual(3, failures)
        self.assertEqual([("GET", "/ruuvi.json")] * 3 + [("GET", "/info.json"), ("GET", "/ruuvi.json")],
                         self.gateway.hotspot_calls[-5:])
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_lost_wifi_reply_with_incomplete_snapshot_preserves_the_initiating_error(self) -> None:
        respond: Callable[[requests.PreparedRequest], FakeResponse] = self.gateway.setup_response

        def lose_reply(request: requests.PreparedRequest) -> FakeResponse:
            try:
                return respond(request)
            except requests.Timeout:
                del self.gateway.fields["eth_dns1"]
                raise

        self.gateway.lost = "/connect.json"
        with mock.patch.object(self.gateway, "setup_response", side_effect=lose_reply):
            self.assertFalse(self.run_bench())
        self.assertEqual([("POST", "/connect.json"), ("GET", "/info.json"), ("GET", "/ruuvi.json")],
                         self.gateway.hotspot_calls[-3:])
        self.assertEqual(1, self.gateway.hotspot_calls.count(("POST", "/connect.json")))
        self.assertIn("GatewayConnectionError", self.stream.getvalue())
        self.assertIn("Unexpected Gateway configuration", self.stream.getvalue())
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_failed_wifi_request_with_unchanged_baseline_restores_ethernet_only(self) -> None:
        with mock.patch.object(self.bench, "start_wifi", side_effect=GatewayConnectionError("switch unavailable")):
            self.assertFalse(self.run_bench())
        self.assertEqual([("GET", "/info.json"), ("GET", "/ruuvi.json")] * 2 + [
            ("DELETE", "/connect.json"), ("GET", "/ruuvi.json"), ("POST", "/connect.json"),
            ("GET", "/status.json"), ("GET", "/ruuvi.json"), ("POST", "/ruuvi.json"),
        ], self.gateway.hotspot_calls)
        self.assertEqual({"ssid": ""}, self.gateway.fields["wifi_sta_config"])
        self.assertEqual("PASS", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])
        self.assertIn("switch unavailable", self.stream.getvalue())

    def test_lost_wifi_reply_is_not_replayed_and_recovery_checks_actual_state(self) -> None:
        self.gateway.lost = "/connect.json"
        self.assertFalse(self.run_bench())
        self.check_restored()
        self.assertEqual([
            ("GET", "/info.json"), ("GET", "/ruuvi.json"), ("GET", "/auth"), ("POST", "/connect.json"),
            ("GET", "/info.json"), ("GET", "/ruuvi.json"), ("DELETE", "/connect.json"), ("GET", "/ruuvi.json"),
            ("POST", "/ruuvi.json"), ("POST", "/connect.json"), ("GET", "/status.json"), ("GET", "/ruuvi.json"),
            ("POST", "/ruuvi.json"),
        ], self.gateway.hotspot_calls)
        self.assertNotIn("Wi-Fi", self.bench.events)
        self.assertIn("GatewayConnectionError", self.stream.getvalue())

    def test_timeout_during_wifi_callback_still_restores_wired_operation(self) -> None:
        self.bench.on_wifi.side_effect = TimeoutError("callback timeout")
        self.assertFalse(self.run_bench())
        self.check_restored()
        self.assertIn("callback timeout", self.stream.getvalue())

    def test_runner_exit_restores_ethernet_and_releases_radio_before_propagating(self) -> None:
        self.bench.on_wifi.side_effect = SystemExit(2)
        self.discover()
        with self.assertRaisesRegex(SystemExit, "2"):
            self.bench.measure_uplinks()
        self.check_restored()
        self.assertIsNone(self.bench.radio.active)
        self.assertEqual(self.visit.__enter__.call_count, self.visit.__exit__.call_count)

    def test_cancel_reference_selection_after_refresh_does_not_take_over(self) -> None:
        self.host.side_effect = [
            "enabled", "enabled", "test0:wifi:disconnected",
            f"2422 MHz:{REFERENCE}:85:Test:AP\n2412 MHz:02:00:00:00:00:08:62:Test:AP",
        ]
        self.terminal.readline.side_effect = ["q\n"]
        with self.assertRaisesRegex(InvalidSetup, "Cancelled reference"):
            self.discover()
        self.assertEqual([mock.call("refresh"), mock.call("close")], self.client.confirm.call_args_list)
        self.reserve.assert_not_called()

    def test_false_callback_result_is_preserved_after_recovery(self) -> None:
        self.bench.on_wifi.return_value = False
        self.assertFalse(self.run_bench())
        self.check_restored()

    def test_first_setup_snapshot_failure_recovers_ethernet_without_starting_wifi(self) -> None:
        self.discover()
        with mock.patch.object(Path, "write_text", side_effect=OSError("snapshot disk full")):
            self.assertFalse(self.bench.measure_uplinks())
        self.assertIn("snapshot disk full", self.stream.getvalue())
        self.assertTrue(self.bench.log.failed)
        self.assertFalse(self.bench.log.recovering)
        self.assertEqual("PASS", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])
        self.assertIsNone(self.bench.recovery)
        self.assertFalse(self.gateway.hotspot_open)
        self.assertFalse(self.gateway.wifi)
        self.assertEqual({"ssid": ""}, self.gateway.fields["wifi_sta_config"])
        self.assertNotIn(("GET", "/auth"), self.gateway.hotspot_calls)
        self.assertEqual(1, self.gateway.hotspot_calls.count(("POST", "/connect.json")))
        self.assertEqual("restored", self.bench.events[-1])
        self.assertIsNone(self.bench.radio.active)

    def test_setup_without_wifi_also_recovers_on_initial_snapshot_failure(self) -> None:
        self.discover()
        with self.bench.radio.dedicated(), mock.patch.object(
            Path, "write_text", side_effect=OSError("disk full"),
        ), self.assertRaisesRegex(OSError, "disk full"), self.bench.setup(wifi=False):
            self.fail("Must skip the setup operation after an evidence failure")
        self.assertFalse(self.gateway.hotspot_open)
        self.assertEqual("PASS", self.bench.results["Ethernet recovery"])
        self.assertIsNone(self.bench.radio.active)

    def test_unwritable_http_evidence_still_verifies_setup_before_recovery(self) -> None:
        self.discover()
        with mock.patch.object(self.log, "write_http_response", side_effect=self.fail_setup_response_log):
            self.assertFalse(self.bench.measure_uplinks())
        self.assertTrue(self.bench.log.failed)
        self.assertEqual("PASS", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])
        self.assertFalse(self.gateway.hotspot_open)
        self.assertNotIn(("GET", "/auth"), self.gateway.hotspot_calls)

    def fail_setup_response_log(self, _response: requests.Response) -> None:
        if self.gateway.hotspot_calls:
            raise OSError("log full")

    def test_snapshot_failure_with_changed_setup_baseline_blocks_all_writes(self) -> None:
        def fail(path: Path, _text: str, **_options: str) -> int:
            self.assertEqual("wifi-info.json", path.name)
            self.gateway.fields["coordinates"] = "changed during save"
            raise OSError("snapshot unavailable")

        self.discover()
        with mock.patch.object(Path, "write_text", fail):
            self.assertFalse(self.bench.measure_uplinks())
        self.assertIn(("GET", "/ruuvi.json"), self.gateway.hotspot_calls)
        self.assertTrue(all(method == "GET" for method, _ in self.gateway.hotspot_calls))
        self.assertIn("snapshot unavailable", self.stream.getvalue())
        self.assertIn("configuration differs", self.stream.getvalue())
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_snapshot_failure_with_changed_setup_identity_blocks_all_writes(self) -> None:
        def fail(path: Path, _text: str, **_options: str) -> int:
            self.assertEqual("wifi-info.json", path.name)
            self.gateway.wrong_identity = True
            raise OSError("snapshot unavailable")

        self.discover()
        with mock.patch.object(Path, "write_text", fail):
            self.assertFalse(self.bench.measure_uplinks())
        self.assertGreaterEqual(self.gateway.hotspot_calls.count(("GET", "/info.json")), 2)
        self.assertTrue(all(method == "GET" for method, _ in self.gateway.hotspot_calls))
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_reporting_failure_does_not_block_restoration(self) -> None:
        self.bench.on_wifi.side_effect = self.fail_evidence
        self.assertFalse(self.run_bench())
        self.check_restored()
        self.assertTrue(self.bench.log.failed)

    def fail_evidence(self) -> None:
        with mock.patch.object(self.log, "write", side_effect=OSError("evidence unavailable")):
            self.bench.log.write("RESULT", "fixture")

    def test_first_error_remains_visible_when_ethernet_recovery_fails(self) -> None:
        self.bench.on_wifi.side_effect = TimeoutError("original failure")
        self.gateway.corrupt_recovery = True
        self.assertFalse(self.run_bench())
        self.assertIn("original failure", self.stream.getvalue())
        self.assertIn("Unexpected public configuration", self.stream.getvalue())
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_failed_cleanup_stops_additional_reservations(self) -> None:
        self.visit.__exit__.side_effect = RadioCleanupError("unverified")
        self.assertFalse(self.run_bench())
        self.assertEqual("ERROR", self.bench.results["Host radio restoration"])
        self.assertEqual("NOT RUN", self.bench.results["Ethernet recovery"])
        self.assertEqual(1, self.reserve.call_count)
        self.assertEqual([], self.gateway.hotspot_calls)
        with self.assertRaisesRegex(InvalidSetup, "not verified"):
            self.bench.radio.reserve()
        self.reserve.assert_called_once()

    def test_association_rejection_releases_before_retry(self) -> None:
        self.radio.join.side_effect = [AssociationFailed("rejected"), None, None, None]
        self.assertTrue(self.run_bench(), self.bench.messages)
        self.check_restored()
        self.assertEqual(4, self.visit.__exit__.call_count)

    def test_closure_allows_an_open_observation_and_two_slow_absences(self) -> None:
        self.discover()
        elapsed: float = 0
        budgets: list[float] = []

        def reserve(_visit: mock.MagicMock) -> mock.MagicMock:
            nonlocal elapsed
            elapsed += 3
            return self.radio

        def scan(seconds: float) -> str | None:
            nonlocal elapsed
            budgets.append(seconds)
            self.assertGreaterEqual(seconds, 18)
            elapsed += 18
            return HOTSPOT if len(budgets) == 1 else None

        def sleep(seconds: float) -> None:
            nonlocal elapsed
            elapsed += seconds

        self.clock.monotonic.side_effect = lambda: elapsed
        self.clock.sleep.side_effect = sleep
        self.visit.__enter__.side_effect = reserve
        self.radio.scan.side_effect = scan
        self.bench.radio.verify_closed()
        self.assertEqual(3, len(budgets))
        self.assertGreater(elapsed, 55)
        self.visit.__exit__.assert_called_once()

    def test_reservation_time_does_not_consume_the_closure_scan_budget(self) -> None:
        self.discover()
        self.clock.monotonic.side_effect = None
        self.clock.monotonic.return_value = 0

        def reserve(_visit: mock.MagicMock) -> mock.MagicMock:
            self.clock.monotonic.return_value += 40
            return self.radio

        def scan(seconds: float) -> str | None:
            self.assertEqual(25, seconds)
            self.clock.monotonic.return_value += 24
            return HOTSPOT if self.radio.scan.call_count == 1 else None

        self.visit.__enter__.side_effect = reserve
        self.radio.scan.side_effect = scan
        self.bench.radio.verify_closed()
        self.assertEqual(3, self.radio.scan.call_count)
        self.visit.__exit__.assert_called_once()

    def test_late_second_absence_cannot_confirm_closure(self) -> None:
        self.discover()
        self.clock.monotonic.side_effect = None
        self.clock.monotonic.return_value = 0

        def scan(_seconds: float) -> None:
            if self.radio.scan.call_count == 2:
                self.clock.monotonic.return_value += 120

        self.radio.scan.side_effect = scan
        with self.assertRaisesRegex(InvalidSetup, "closure within"):
            self.bench.radio.verify_closed()
        self.assertEqual(2, self.radio.scan.call_count)
        self.visit.__exit__.assert_called_once()

    def test_interrupted_observation_cannot_establish_closure(self) -> None:
        self.discover()
        self.radio.scan.side_effect = [None, ScanInterrupted("no completion"), None, None]
        self.bench.radio.verify_closed()
        self.assertEqual(4, self.radio.scan.call_count)
        self.visit.__exit__.assert_called_once()

    def test_changed_hotspot_after_handoff_blocks_all_further_writes(self) -> None:
        self.radio.scan.side_effect = [None, None, HOTSPOT, "02:00:00:00:00:07"]
        self.radio.frequency = 2412
        self.assertFalse(self.run_bench())
        self.assertEqual(("POST", "/connect.json"), self.gateway.hotspot_calls[-1])
        self.assertEqual(1, self.radio.join.call_count)
        self.assertEqual(1, self.terminal.readline.call_count)
        self.assertIn("identity changed", self.bench.recovery or "")
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_cleanup_failure_after_wrong_identity_reports_both_problems(self) -> None:
        self.gateway.wrong_identity = True
        self.visit.__exit__.side_effect = [False, RadioCleanupError("cleanup unconfirmed")]
        self.assertFalse(self.run_bench())
        self.assertIn("Hotspot identity", self.stream.getvalue())
        self.assertIn("cleanup unconfirmed", self.stream.getvalue())
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])
        self.assertEqual("ERROR", self.bench.results["Host radio restoration"])
        self.assertIn("Check the host adapter", self.bench.recovery or "")

    def test_partial_setup_configuration_is_never_overwritten(self) -> None:
        self.discover()
        self.radio.join.side_effect = lambda: self.gateway.fields.pop("fw_ver")
        self.assertFalse(self.bench.measure_uplinks())
        self.assertEqual([("GET", "/info.json"), ("GET", "/ruuvi.json")], self.gateway.hotspot_calls)
        self.assertEqual("ERROR", self.bench.results["Ethernet recovery"])

    def test_reporting_outage_during_recovery_retains_recovery_result(self) -> None:
        def write(_label: str, _value: Any = "") -> None:
            if self.bench.log.recovering:
                raise OSError("log full")

        with mock.patch.object(self.log, "write", side_effect=write):
            self.assertFalse(self.run_bench())
        self.check_restored()
        self.assertTrue(self.bench.log.failed)

    def test_lost_setup_reply_with_transient_identity_read_retries_only_the_read(self) -> None:
        self.gateway.lost = "/connect.json"
        self.gateway.unreachable_recovery_reads = 1
        self.assertFalse(self.run_bench())
        self.check_restored()
        self.assertEqual(3, self.gateway.hotspot_calls.count(("GET", "/info.json")))
        self.assertEqual(2, self.gateway.hotspot_calls.count(("POST", "/connect.json")))

    def test_hotspot_never_closes_times_out_without_handoff(self) -> None:
        self.radio.scan.side_effect = None
        self.radio.scan.return_value = HOTSPOT
        self.assertFalse(self.run_bench())
        self.assertEqual([], self.gateway.hotspot_calls)
        self.assertEqual(["baseline"], self.bench.events)
        self.assertIn("closure within", self.stream.getvalue())
        self.assertEqual("PASS", self.bench.results["Host radio restoration"])

    def test_recovery_single_channel_miss_requires_full_check(self) -> None:
        self.discover()
        self.bench.radio.last_hotspot_frequency = 2412
        self.radio.scan.side_effect = [None, HOTSPOT]
        self.radio.frequency = 2422
        with self.bench.radio.dedicated():
            self.bench.radio.join(prefer_last_channel=True, stop_if_closed=True)
        self.assertEqual([2412, None], [call.kwargs["channel"] for call in self.radio.scan.call_args_list])
        self.radio.join.assert_called_once()

    def test_missing_credentials_for_new_profile_stops_before_radio_access(self) -> None:
        self.bench.config = replace(CONFIG, wifi_password=None)
        with self.assertRaisesRegex(InvalidSetup, "wifi_password"):
            self.discover()
        self.discovery.assert_not_called()
        self.reserve.assert_not_called()

    def test_invalid_status_cannot_confirm_connectivity(self) -> None:
        address: str
        for address in ("0.0.0.0", "127.0.0.1", "169.254.1.1", "10.10.0.15", "invalid"):
            with self.subTest(address=address):
                self.assertIsNone(uplink.connected_ip({"ssid": None, "urc": 0, "ip": address}, None))
        self.assertIsNone(uplink.connected_ip({"ssid": None, "urc": False, "ip": TARGET.address}, None))
        self.assertIsNone(uplink.connected_ip({"ssid": "unexpected", "urc": 0, "ip": TARGET.address}, None))
        self.assertFalse(uplink.same_public_value({"flags": [1]}, {"flags": [True]}))
