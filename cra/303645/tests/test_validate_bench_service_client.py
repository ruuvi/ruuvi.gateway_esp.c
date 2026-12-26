"""Offline checks of the operator workflow through the real CRA and Requests clients."""

from __future__ import annotations

import gzip
import io
import json
import socket
import struct
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest import mock

import requests
from requests.adapters import HTTPAdapter
from urllib3.response import HTTPResponse

import validate_bench_service_client as validator
from lib import bench_service

MAC: str = "aa:bb:cc:dd:ee:ff"
DEVICE: str = "00:11:22:33:44:55:66:77"
CONFIG: str = f"gw_hostname=gateway.local\ngw_mac={MAC}\ngw_id={DEVICE}\nwifi_ssid=Lab\nwifi_password=never-share\n"
LAN: str = "http://192.0.2.1/auth"
INFO: str = "http://10.10.0.1/info.json"
WIZARD: str = "http://10.10.0.1/"
MATCH: list[str] = ["02:03:04:05:06:07", "2437"]
BODY_LIMIT: int = 1024 * 1024


def streamed(status: int, wire: bytes = b"", headers: dict[str, str] | None = None) -> requests.Response:
    response: requests.Response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response.raw = HTTPResponse(body=io.BytesIO(wire), headers=response.headers, preload_content=False)
    return response


def identity_response(mac: str = MAC.upper(), device_id: str = DEVICE) -> requests.Response:
    return streamed(200, json.dumps({"DEVICE_ADDR": mac, "DEVICE_ID": device_id}).encode())


@dataclass(frozen=True)
class Request:
    method: str
    url: str
    body: bytes | str | None
    source: tuple[str, int] | None
    interface: bytes | None


class Clock:
    def __init__(self) -> None:
        self.elapsed: float = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds


class StationVerifierTests(unittest.TestCase):
    def test_host_check_uses_the_same_adapter_and_baseline_on_each_visit(self) -> None:
        radio: mock.Mock = mock.Mock()
        host: mock.Mock = mock.Mock()
        config: validator.DutConfig = validator.DutConfig(DEVICE, MAC, "gateway.local", wifi_ssid="Lab")
        target: bench_service.RadioTarget = bench_service.RadioTarget(
            "wlx1122", "192.0.2.1", bench_service.Route("eth0", "192.0.2.5"), ifindex=7,
        )
        paths: list[str] = validator.sys.path.copy()
        with mock.patch.dict("sys.modules", {"configure_radio": radio, "validate_bench_service": host}):
            verify: Callable[[], None] = validator.station_verifier(config, target)
        self.assertEqual(paths, validator.sys.path)
        radio.RadioConfig.assert_called_once_with("wlx1122", "Configure Ruuvi Gateway EEFF", "Lab")
        host.snapshot.assert_called_once_with(radio.RadioConfig.return_value)
        host.check_restoration.assert_not_called()
        verify()
        verify()
        self.assertEqual([mock.call(radio.RadioConfig.return_value, host.snapshot.return_value)] * 2,
                         host.check_restoration.call_args_list)

    def test_missing_host_helper_restores_import_path(self) -> None:
        paths: list[str] = validator.sys.path.copy()
        with mock.patch.dict("sys.modules", {"configure_radio": None}), self.assertRaises(ImportError):
            validator.station_verifier(mock.Mock(), mock.Mock())
        self.assertEqual(paths, validator.sys.path)


class ClientValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        stack: ExitStack = ExitStack()
        self.addCleanup(stack.close)
        root: Path = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.directory: Path = root / "cra" / "303645" / "tests"
        self.directory.mkdir(parents=True)
        self.settings: Path = root / "integration_tests" / ".test_results" / "secrets.json"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text('{"wifi_adapter":"wlx1122","wifi_password":"private-settings"}')
        self.env: Path = self.directory / ".env"
        self.env.write_text(CONFIG)
        self.clock: Clock = Clock()
        self.output: list[str] = []
        self.prompt: mock.Mock = mock.Mock(return_value="")
        self.channels: list[mock.MagicMock] = []
        self.packets: list[dict[str, Any]] = []
        self.requests: list[Request] = []
        self.scans: list[Any] = [None, MATCH, None, None]
        self.responses: dict[str, Any] = {
            "hello": 3, "dhcp_check": True, "close": True, "assessment": 7, "lan_assessment": 6,
            "target": "02:aa:bb:cc:dd:ee", "reserve": "wlx1122", "take": True,
            "join": "10.10.0.3", "lease": "10.10.0.3", "leave": True,
        }
        self.lan_route: dict[str, Any] = {"dev": "eth0", "prefsrc": "192.0.2.5"}
        self.info: requests.Response = identity_response()
        self.overrides: dict[str, requests.Response] = {}
        self.streaming: list[bool] = []
        self.accept_encoding: list[str | None] = []
        self.final_lease: str = "10.10.0.3"
        self.wizard_status: int = 200
        self.wizard: bytes = b"<title>Ruuvi Gateway Setup Wizard</title>"
        self.lan_status: int = 401
        self.lan_errors: int = 0
        self.uid: mock.Mock = stack.enter_context(mock.patch.object(validator.os, "geteuid", return_value=1000))
        self.terminal: mock.Mock = stack.enter_context(mock.patch.object(validator.sys, "stdin"))
        self.terminal.isatty.return_value = True
        stack.enter_context(mock.patch.object(validator, "time", self.clock))
        stack.enter_context(mock.patch.object(socket, "socket", side_effect=self.make_socket))
        stack.enter_context(mock.patch.object(socket, "if_nametoindex", return_value=7))
        self.station: mock.Mock = stack.enter_context(mock.patch.object(validator, "station_verifier"))
        self.restored: mock.Mock = self.station.return_value
        self.resolve: mock.Mock = stack.enter_context(mock.patch.object(bench_service, "system_resolver"))
        self.resolve.return_value = [(2, 1, 6, "", ("192.0.2.1", 0))]
        self.routes: mock.Mock = stack.enter_context(mock.patch.object(subprocess, "run", side_effect=self.route))
        stack.enter_context(mock.patch.object(HTTPAdapter, "send", autospec=True, side_effect=self.http))

    def make_socket(self, family: int, kind: int) -> mock.MagicMock:
        channel: mock.MagicMock = mock.MagicMock()
        channel.__enter__.return_value = channel
        if family == socket.AF_UNIX and kind == socket.SOCK_SEQPACKET:
            self.channels.append(channel)
            channel.getsockopt.return_value = struct.pack("iII", 101, 0, 0)
            channel.send.side_effect = self.send
            channel.recv.side_effect = self.receive
        elif (family, kind) != (socket.AF_INET, socket.SOCK_STREAM):
            raise AssertionError("unexpected socket type")
        return channel

    def send(self, packet: bytes) -> int:
        self.packets.append(json.loads(packet))
        return len(packet)

    def receive(self, _count: int) -> bytes:
        operation: str = self.packets[-1]["op"]
        result: Any = self.scans.pop(0) if operation == "scan" else self.responses[operation]
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, dict):
            return json.dumps(result).encode()
        return json.dumps({"ok": result}).encode()

    def route(self, command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.assertEqual(["ip", "-j", "-4", "route", "get"], command[:-1])
        row: dict[str, Any] = ({"dev": "wlx1122", "prefsrc": "10.10.0.3"} if command[-1] == "10.10.0.1"
                               else self.lan_route)
        return subprocess.CompletedProcess(command, 0, json.dumps([row]).encode())

    def http(self, adapter: HTTPAdapter, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        pool: dict[str, Any] = adapter.poolmanager.connection_pool_kw
        options: list[tuple[int, int, bytes]] = pool.get("socket_options", [])
        interface: bytes | None = next((value for level, key, value in options
                                       if level == socket.SOL_SOCKET and key == socket.SO_BINDTODEVICE), None)
        self.requests.append(Request(request.method, request.url, request.body, pool.get("source_address"), interface))
        self.assertNotIn("Authorization", request.headers)
        self.assertNotIn("Cookie", request.headers)
        self.assertFalse(kwargs.get("proxies"))
        self.assertIsNotNone(kwargs.get("timeout"))
        self.streaming.append(kwargs.get("stream") is True)
        self.accept_encoding.append(request.headers.get("Accept-Encoding"))
        if request.url in self.overrides:
            return self.overrides[request.url]
        if request.url == LAN:
            if self.lan_errors:
                self.lan_errors -= 1
                raise requests.ConnectionError("unavailable")
            return streamed(self.lan_status)
        if request.url == INFO:
            return self.info
        self.assertEqual(WIZARD, request.url)
        self.responses["lease"] = self.final_lease
        return streamed(self.wizard_status, gzip.compress(self.wizard), {"Content-Encoding": "gzip"})

    def execute(self, *args: str) -> int:
        return validator.main(list(args), directory=self.directory, prompt=self.prompt, output=self.output.append)

    def operations(self) -> list[str]:
        return [packet["op"] for packet in self.packets]

    def evidence(self) -> str:
        path: Path = next((self.directory / "logs").glob("validate_bench_service_client_*.log"))
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        return path.read_text()

    def test_requires_explicit_mode_and_rejects_case_in_check(self) -> None:
        args: list[str]
        for args in ([], ["--check", "--live"], ["--check", "--case", "cancel"], ["--liv"],
                     ["--check", "--case", "pre-take"], ["--case", "pre-take"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.execute(*args)
        self.assertFalse(self.channels)
        self.assertFalse(self.requests)

    def test_root_and_noninteractive_hotspot_are_rejected_before_contact(self) -> None:
        self.uid.return_value = 0
        self.assertEqual(2, self.execute("--check"))
        self.uid.return_value = 1000
        self.terminal.isatty.return_value = False
        self.assertEqual(2, self.execute("--live"))
        self.assertFalse(self.channels)
        self.assertFalse(self.requests)
        self.assertFalse((self.directory / "logs").exists())

    def test_log_creation_failure_stops_before_the_socket(self) -> None:
        with mock.patch.object(validator.EvidenceLog, "create", side_effect=PermissionError("private details")):
            self.assertEqual(2, self.execute("--check"))
        self.assertFalse(self.channels)
        self.assertIn("PermissionError", self.output[-1])
        self.assertNotIn("private details", self.output[-1])

    def test_check_reports_service_failure_without_hardware_advice(self) -> None:
        self.responses["hello"] = 2
        self.assertEqual(2, self.execute("--check"))
        self.assertEqual(["hello"], self.operations())
        self.assertNotIn("Check the station", "\n".join(self.output))
        self.assertIn("OVERALL VERDICT: ERROR", self.evidence())

    def test_check_needs_no_settings_radio_or_gateway(self) -> None:
        self.env.unlink()
        self.settings.unlink()
        self.assertEqual(0, self.execute("--check"))
        self.assertEqual(["hello", "close", "hello", "dhcp_check"], self.operations())
        self.assertEqual(2, len(self.channels))
        self.station.assert_not_called()
        self.resolve.assert_not_called()
        self.routes.assert_not_called()
        self.prompt.assert_not_called()
        self.assertFalse(self.requests)
        self.assertIn("OVERALL VERDICT: PASS", self.evidence())

    def test_failed_check_blocks_live_work_without_leaking_service_details(self) -> None:
        self.responses["dhcp_check"] = {"error": "private diagnostic"}
        self.assertEqual(2, self.execute("--live"))
        self.assertNotIn("private diagnostic", "\n".join(self.output))
        self.assertNotIn("Check the station", "\n".join(self.output))
        self.assertIn("OVERALL VERDICT: ERROR", self.evidence())
        self.assertFalse(self.requests)
        self.resolve.assert_not_called()

    def test_missing_config_blocks_hardware(self) -> None:
        self.env.unlink()
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("InvalidConfig", self.evidence())
        self.assertIn(f"Missing {self.env}", self.output[-1])
        self.assertIn("this worktree", self.output[-1])
        self.assertNotIn("Check the station", "\n".join(self.output))
        self.assertEqual(["hello", "close", "hello", "dhcp_check"], self.operations())
        self.resolve.assert_not_called()
        self.prompt.assert_not_called()
        self.assertFalse(self.requests)

    def test_unreadable_env_is_distinct_from_missing_settings(self) -> None:
        self.env.unlink()
        self.env.mkdir()
        self.assertEqual(2, self.execute("--live"))
        self.assertIn(f"Cannot read {self.env}", self.output[-1])
        self.assertNotIn("assessment", self.operations())
        self.assertFalse(self.requests)

    def test_invalid_env_does_not_echo_untrusted_content_or_suggest_recovery(self) -> None:
        self.env.write_text(CONFIG + "private-key-text=private-value\n")
        self.assertEqual(2, self.execute("--live"))
        self.assertIn(f"Invalid {self.env}", self.output[-1])
        self.assertNotIn("private-key-text", "\n".join(self.output))
        self.assertNotIn("private-value", "\n".join(self.output))
        self.assertNotIn("Check the station", "\n".join(self.output))
        self.assertNotIn("assessment", self.operations())
        self.assertFalse(self.requests)

    def test_unset_gateway_identity_prevents_live_access(self) -> None:
        self.env.write_text(CONFIG.replace(DEVICE, "00:00:00:00:00:00:00:00"))
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("nonzero Gateway", self.evidence())
        self.assertNotIn("assessment", self.operations())
        self.assertFalse(self.requests)

    def test_missing_reference_or_wrong_service_identity_blocks_radio(self) -> None:
        self.env.write_text(CONFIG.split("wifi_ssid")[0])
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("wifi_ssid", "\n".join(self.output))
        self.env.write_text(CONFIG)
        self.responses["assessment"] = {"error": "wrong gateway"}
        self.assertEqual(2, self.execute("--live"))
        self.assertIn({"op": "assessment", "gw_mac": MAC.upper()}, self.packets)
        self.assertFalse(self.requests)
        self.assertNotIn("reserve", self.operations())

    def test_routed_lan_and_bad_http_baseline_block_takeover(self) -> None:
        self.lan_route["gateway"] = "192.0.2.254"
        self.assertEqual(2, self.execute("--live"))
        self.assertFalse(self.requests)
        del self.lan_route["gateway"]
        self.lan_status = 500
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual([LAN], [request.url for request in self.requests])
        self.assertNotIn("reserve", self.operations())
        self.prompt.assert_not_called()

    def test_pre_take_runs_three_fresh_reservations_without_take_or_operator(self) -> None:
        self.terminal.isatty.return_value = False
        self.assertEqual(0, self.execute("--live", "--case", "pre-take"), self.output)
        neighbor: list[str] = ["hello", "lan_assessment", "target"]
        sessions: list[str] = ["hello", "reserve", "close", "hello", "reserve", "hello", "reserve", "close"]
        self.assertEqual(["hello", "close", "hello", "dhcp_check", "hello", "assessment", "close"] +
                         neighbor + sessions + neighbor, self.operations())
        self.assertEqual([LAN, LAN], [request.url for request in self.requests])
        self.assertEqual([3, 2, 3], [channel.recv.call_count for channel in self.channels[4:7]])
        self.assertTrue(all(channel.__exit__.called for channel in self.channels))
        self.assertEqual([{"op": "reserve", "adapter": "wlx1122", "ssid": "Lab", "suffix": "EEFF"}] * 3,
                         [packet for packet in self.packets if packet["op"] == "reserve"])
        self.station.assert_called_once()
        self.assertEqual(3, self.restored.call_count)
        self.resolve.assert_called_once()
        self.prompt.assert_not_called()
        self.assertFalse(self.clock.sleeps)
        log: str = self.evidence()
        self.assertIn("PASS  Bind failure", log)
        self.assertIn("PASS  Simulated lost", log)
        self.assertIn("PASS  Fresh reservation", log)
        self.assertIn("OVERALL VERDICT: PASS", log)
        self.assertNotIn("never-share", log)
        self.assertNotIn("private-settings", log)

    def test_pre_take_unavailable_station_stops_before_reservation(self) -> None:
        self.station.side_effect = OSError("private failure")
        self.assertEqual(2, self.execute("--live"))
        self.assertNotIn("reserve", self.operations())
        self.assertNotIn("private failure", str(self.output))
        self.prompt.assert_not_called()

    def test_pre_take_checks_host_on_failure_and_stops_on_changed_station(self) -> None:
        self.restored.side_effect = [None, OSError("station changed")]
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(2, self.operations().count("reserve"))
        self.assertEqual("reserve", self.operations()[-1])
        self.assertNotIn("take", self.operations())
        self.assertNotIn("PASS  Simulated lost", self.evidence())
        self.assertIn("station changed", self.evidence())
        self.prompt.assert_not_called()

    def test_pre_take_lost_reply_cannot_hide_a_real_route_change(self) -> None:
        receive: Callable[[int], bytes] = self.receive

        def move_route(count: int) -> bytes:
            if self.operations()[-1] == "reserve" and self.operations().count("reserve") == 2:
                self.lan_route["table"] = 123
            return receive(count)

        with mock.patch.object(self, "receive", side_effect=move_route):
            self.assertEqual(2, self.execute("--live"))
        self.assertEqual(2, self.restored.call_count)
        self.assertEqual(2, self.operations().count("reserve"))
        self.assertNotIn("take", self.operations())
        self.assertIn("route changed", self.evidence())
        self.assertNotIn("PASS  Simulated lost", self.evidence())

    def test_pre_take_unverified_route_cannot_be_hidden_by_a_later_successful_recheck(self) -> None:
        interrupted: bool = False

        def fail_cleanup(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal interrupted
            if not interrupted and self.operations().count("reserve") == 2:
                interrupted = True
                raise subprocess.TimeoutExpired("ip", 5)
            return self.route(command, **kwargs)

        self.routes.side_effect = fail_cleanup
        self.assertEqual(2, self.execute("--live"))
        self.assertTrue(interrupted)
        self.assertEqual(2, self.restored.call_count)
        self.assertEqual(2, self.operations().count("reserve"))
        self.assertIn("Cannot verify host IPv4 route", self.evidence())
        self.assertNotIn("PASS  Simulated lost", self.evidence())
        self.assertNotIn("take", self.operations())

    def test_pre_take_guard_rejects_take_before_the_request_reaches_the_service(self) -> None:
        @contextmanager
        def unexpected_take(*_args: Any, **_kwargs: Any) -> Iterator[None]:
            client: bench_service.BenchClient
            with bench_service.bench_connection() as client:
                client.confirm("take")
                yield

        with mock.patch.object(validator, "open_radio", unexpected_take):
            self.assertEqual(2, self.execute("--live", "--case", "pre-take"))
        self.assertNotIn("take", self.operations())
        self.assertIn("Unexpected request before takeover", self.evidence())
        self.restored.assert_called_once()

    def test_pre_take_unexpected_success_is_an_error_and_cannot_reach_cancellation(self) -> None:
        with mock.patch.object(validator, "open_radio", return_value=nullcontext()):
            self.assertEqual(2, self.execute("--live"))
        self.assertIn("Unexpected station takeover", self.evidence())
        self.assertNotIn("RUN   cancellation", self.evidence())
        self.restored.assert_called_once()

    def test_pre_take_only_the_injected_timeout_can_pass(self) -> None:
        error: Any

        def fail_second() -> None:
            self.responses["reserve"] = error

        for error in (TimeoutError(), KeyboardInterrupt(), {"error": "busy"}, "different-adapter"):
            with self.subTest(error=error):
                self.responses["reserve"] = "wlx1122"
                self.packets.clear()
                self.restored.reset_mock()
                self.restored.side_effect = fail_second
                self.output.clear()
                self.assertEqual(2, self.execute("--live"), self.output)
                self.assertEqual(2, self.restored.call_count)
                self.assertEqual(2, self.operations().count("reserve"))
                self.assertNotIn("take", self.operations())
                self.assertNotIn("PASS  Simulated lost", str(self.output))
                self.prompt.assert_not_called()

    def test_pre_take_requires_close_acknowledgement_before_loss_simulation(self) -> None:
        def reject_close(*_args: Any) -> mock.Mock:
            self.responses["close"] = False
            return self.restored

        self.station.side_effect = reject_close
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(["hello", "reserve", "close"], self.operations()[-3:])
        self.assertEqual(1, self.operations().count("reserve"))
        self.restored.assert_called_once()
        self.assertIn("radio restoration unverified", self.output[-2])
        self.assertNotIn("PASS  Bind failure", self.evidence())

    def test_pre_take_reacquisition_must_succeed_after_dropped_reply(self) -> None:
        def keep_lock() -> None:
            if self.restored.call_count == 2:
                self.responses["reserve"] = {"error": "USB station reservation unavailable"}

        self.restored.side_effect = keep_lock
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(3, self.operations().count("reserve"))
        self.assertEqual(3, self.restored.call_count)
        self.assertNotIn("take", self.operations())
        self.assertIn("PASS  Simulated lost", self.evidence())
        self.assertNotIn("PASS  Fresh reservation", self.evidence())
        self.assertIn("OVERALL VERDICT: ERROR", self.evidence())

    def test_pre_take_changed_neighbor_blocks_remaining_live_cases(self) -> None:
        def change_neighbor() -> None:
            self.responses["target"] = "02:aa:bb:cc:dd:ef"

        self.restored.side_effect = change_neighbor
        self.assertEqual(2, self.execute("--live", "--case", "all"))
        self.assertEqual(3, self.restored.call_count)
        self.assertNotIn("take", self.operations())
        self.assertIn("neighbor changed", self.evidence())
        self.assertNotIn("PASS  Validation complete", self.evidence())
        self.prompt.assert_not_called()

    def test_cancel_unwinds_an_active_reservation_then_rechecks_lan(self) -> None:
        self.terminal.isatty.return_value = False
        self.assertEqual(0, self.execute("--live", "--case", "cancel"))
        self.assertEqual(["hello", "close", "hello", "dhcp_check", "hello", "assessment", "close",
                          "hello", "lan_assessment", "target", "hello", "reserve", "take", "scan", "close",
                          "hello", "lan_assessment", "target"], self.operations())
        self.assertEqual([LAN, LAN], [request.url for request in self.requests])
        self.assertIn("Cancellation and radio cleanup", self.evidence())
        self.station.assert_not_called()
        self.prompt.assert_not_called()

    def test_operator_interrupt_is_not_mistaken_for_the_simulation(self) -> None:
        with mock.patch.object(validator, "scan", side_effect=KeyboardInterrupt()):
            self.assertEqual(2, self.execute("--live", "--case", "cancel"))
        self.assertEqual(["take", "close"], self.operations()[-2:])
        self.assertNotIn("Cancellation and radio cleanup", self.evidence())
        self.assertIn("operator cancelled", self.evidence())

    def test_full_sequence_binds_both_reads_and_releases_before_prompt_and_expiry(self) -> None:
        def ready(_message: str) -> str:
            self.assertEqual(1, self.operations().count("take"))
            self.assertEqual(1, self.operations().count("scan"))
            self.assertTrue(all(channel.__exit__.called for channel in self.channels))
            return ""

        self.prompt.side_effect = ready
        self.assertEqual(0, self.execute("--live"), self.output)
        self.prompt.assert_called_once()
        lan: Request = Request("GET", LAN, None, None, None)
        self.assertEqual([lan, lan, lan, Request("GET", INFO, None, ("10.10.0.3", 0), b"wlx1122\0"),
                          Request("GET", WIZARD, None, ("10.10.0.3", 0), b"wlx1122\0"), lan], self.requests)
        visit: list[str] = ["hello", "reserve", "take", "scan"]
        neighbor: list[str] = ["hello", "lan_assessment", "target"]
        self.assertEqual(["hello", "close", "hello", "dhcp_check", "hello", "assessment", "close"] + neighbor +
                         ["hello", "reserve", "close", "hello", "reserve", "hello", "reserve", "close"] + neighbor +
                         visit + ["close"] + neighbor + visit + ["join", "lease", "lease", "lease", "leave", "close"] +
                         visit + ["scan", "close"] + neighbor, self.operations())
        self.assertEqual({"op": "reserve", "adapter": "wlx1122", "ssid": "Lab", "suffix": "EEFF"},
                         next(packet for packet in self.packets if packet["op"] == "reserve"))
        self.resolve.assert_called_once()
        self.assertEqual([65, 1], self.clock.sleeps)
        self.assertTrue(all(channel.__exit__.called for channel in self.channels))
        log: str = self.evidence()
        self.assertIn("LAN BASELINE", log)
        self.assertIn('"neighbor": "02:aa:bb:cc:dd:ee"', log)
        self.assertEqual([True] * 6, self.streaming)
        self.assertEqual(["gzip, identity"] * 6, self.accept_encoding)
        self.assertIn('"encoding": "gzip"', log)
        self.assertIn(f'"decoded_bytes": {len(self.wizard)}', log)
        self.assertNotIn("Ruuvi Gateway Setup Wizard", log)
        self.assertNotIn(DEVICE, log)
        self.assertIn("OVERALL VERDICT: PASS", log)
        self.assertEqual(6, log.count("HTTP REQUEST BEGIN"))
        self.assertEqual(6, log.count("HTTP RESPONSE:"))
        private: str
        for private in ("never-share", "private-settings"):
            self.assertNotIn(private, log + str(self.output) + str(self.packets))
        self.assertNotIn(DEVICE, str(self.output))

    def test_exact_identity_and_decoded_gzip_limits_keep_response_bodies_out_of_logs(self) -> None:
        identity: bytes = json.dumps({"DEVICE_ADDR": MAC, "DEVICE_ID": DEVICE}).encode()
        self.info = streamed(200, identity.ljust(BODY_LIMIT), {"Content-Length": str(BODY_LIMIT)})
        self.wizard = self.wizard.ljust(BODY_LIMIT, b"x")
        self.assertEqual(0, self.execute("--live"), self.output)
        log: str = self.evidence()
        self.assertEqual(2, log.count(f'"decoded_bytes": {BODY_LIMIT}'))
        self.assertIn(f'"wire_bytes": {BODY_LIMIT}', log)
        self.assertTrue(self.info.raw.closed)
        self.assertLess(len(log), 16 * 1024)

    def test_oversized_lan_response_blocks_reservation_without_reading_the_rest(self) -> None:
        response: requests.Response = streamed(401, b"x" * (BODY_LIMIT + 64))
        self.overrides[LAN] = response
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(BODY_LIMIT + 1, response.raw.tell())
        self.assertTrue(response.raw.closed)
        self.assertNotIn("reserve", self.operations())
        self.assertIn("on the wire", self.evidence())
        self.assertLess(len(self.evidence()), 16 * 1024)

    def test_redirect_body_is_bounded_before_requests_can_prepare_the_next_request(self) -> None:
        self.info = streamed(302, b"x" * (BODY_LIMIT + 64), {"Location": "https://example.invalid/"})
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(BODY_LIMIT + 1, self.info.raw.tell())
        self.assertTrue(self.info.raw.closed)
        self.assertEqual([LAN, LAN, LAN, INFO, LAN], [request.url for request in self.requests])
        self.assertIn("leave", self.operations())
        self.assertIn("on the wire", self.evidence())
        self.assertLess(len(self.evidence()), 16 * 1024)

    def test_gzip_wire_limit_is_independent_of_decoded_size(self) -> None:
        wire: bytes = gzip.compress(self.wizard.ljust(BODY_LIMIT, b"x"), compresslevel=0)
        self.assertGreater(len(wire), BODY_LIMIT)
        response: requests.Response = streamed(200, wire, {"Content-Encoding": "gzip"})
        self.overrides[WIZARD] = response
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(BODY_LIMIT + 1, response.raw.tell())
        self.assertTrue(response.raw.closed)
        self.assertIn("on the wire", self.output[-2])
        self.assertIn("leave", self.operations())
        self.assertEqual("target", self.operations()[-1])

    def test_gzip_limit_applies_before_accepting_wizard_marker_or_logging_body(self) -> None:
        wire: bytes = gzip.compress(self.wizard.ljust(BODY_LIMIT + 1, b"x"))
        response: requests.Response = streamed(200, wire, {"Content-Encoding": "gzip"})
        self.overrides[WIZARD] = response
        self.assertEqual(2, self.execute("--live"))
        self.assertTrue(response.raw.closed)
        self.assertIn("decoded", self.output[-2])
        self.assertEqual(1, self.operations().count("leave"))
        self.assertEqual("target", self.operations()[-1])
        self.assertNotIn("Ruuvi Gateway Setup Wizard", self.evidence())
        self.assertLess(len(self.evidence()), 16 * 1024)

    def test_oversized_gzip_identity_response_stops_before_wizard(self) -> None:
        body: bytes = json.dumps({"DEVICE_ADDR": MAC, "DEVICE_ID": DEVICE}).encode().ljust(BODY_LIMIT + 1)
        self.info = streamed(200, gzip.compress(body), {"Content-Encoding": "gzip"})
        self.assertEqual(2, self.execute("--live"))
        self.assertTrue(self.info.raw.closed)
        self.assertEqual([LAN, LAN, LAN, INFO, LAN], [request.url for request in self.requests])
        self.assertIn("decoded", self.output[-2])
        self.assertIn("leave", self.operations())

    def test_invalid_truncated_and_trailing_gzip_members_never_pass_with_a_valid_title(self) -> None:
        valid: bytes = gzip.compress(self.wizard)
        wire: bytes
        for wire in (b"invalid", valid[:-1], valid + b"extra", valid + gzip.compress(b"another")):
            with self.subTest(length=len(wire)):
                self.info = identity_response()
                self.scans = [None, MATCH, None, None]
                response: requests.Response = streamed(200, wire, {"Content-Encoding": "gzip"})
                self.overrides[WIZARD] = response
                self.assertEqual(2, self.execute("--live"))
                self.assertIn("gzip", self.output[-2])
                self.assertTrue(response.raw.closed)
                self.assertEqual("target", self.operations()[-1])

    def test_invalid_response_headers_fail_before_accepting_a_wizard(self) -> None:
        headers: dict[str, str]
        for headers in ({"Content-Encoding": "br"}, {"Content-Encoding": "gzip, identity"},
                        {"Content-Length": "bad"}, {"Content-Length": str(BODY_LIMIT + 1)},
                        {"Content-Length": str(len(self.wizard) + 1)}):
            with self.subTest(headers=headers):
                self.info = identity_response()
                self.scans = [None, MATCH, None, None]
                response: requests.Response = streamed(200, self.wizard, headers)
                self.overrides[WIZARD] = response
                self.assertEqual(2, self.execute("--live"))
                self.assertTrue(response.raw.closed)
                self.assertEqual("target", self.operations()[-1])
                if "Content-Encoding" in headers or headers["Content-Length"] == str(BODY_LIMIT + 1):
                    self.assertEqual(0, response.raw.tell())

    def test_short_body_is_rejected_even_if_the_transport_does_not_enforce_length(self) -> None:
        headers: dict[str, str] = {"Content-Length": str(len(self.wizard) + 1)}
        response: requests.Response = streamed(200, self.wizard, headers)
        response.raw.enforce_content_length = False
        self.overrides[WIZARD] = response
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("differs from Content-Length", self.output[-2])
        self.assertTrue(response.raw.closed)
        self.assertIn("leave", self.operations())
        self.assertEqual("target", self.operations()[-1])

    def test_failed_stream_read_closes_response_and_releases_the_station(self) -> None:
        with mock.patch.object(self.info.raw, "read", side_effect=OSError("failed read")):
            self.assertEqual(2, self.execute("--live"))
        self.assertTrue(self.info.raw.closed)
        self.assertEqual([LAN, LAN, LAN, INFO, LAN], [request.url for request in self.requests])
        self.assertIn("leave", self.operations())
        self.assertEqual("target", self.operations()[-1])

    def test_active_hotspot_blocks_prompt_and_join(self) -> None:
        self.scans = [MATCH]
        self.assertEqual(2, self.execute("--live", "--case", "hotspot"))
        self.prompt.assert_not_called()
        self.assertEqual(["take", "scan", "close"], self.operations()[-3:])
        self.assertNotIn("join", self.operations())

    def test_eof_cancellation_and_nonempty_input_never_confirm_the_button(self) -> None:
        self.prompt.side_effect = [EOFError(), KeyboardInterrupt(), "no"]
        self.scans = [None, None, None]
        index: int
        for index in range(3):
            with self.subTest(index=index):
                self.assertEqual(2, self.execute("--live", "--case", "hotspot"))
        self.assertEqual(3, self.operations().count("take"))
        self.assertNotIn("join", self.operations())
        self.assertFalse(self.clock.sleeps)

    def test_wrong_gateway_stops_before_wizard_and_still_releases_and_recovers(self) -> None:
        self.info = identity_response(device_id="00:11:22:33:44:55:66:78")
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual([LAN, LAN, LAN, INFO, LAN], [request.url for request in self.requests])
        self.assertEqual(1, self.operations().count("leave"))
        self.assertEqual([], self.scans)
        self.assertIn("DEVICE_ID", "\n".join(self.output))
        self.assertIn("OVERALL VERDICT: ERROR", self.evidence())

    def test_redirect_is_never_followed_and_cleanup_still_runs(self) -> None:
        self.info = streamed(302, headers={"Location": "https://example.invalid/"})
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual([LAN, LAN, LAN, INFO, LAN], [request.url for request in self.requests])
        self.assertIn("leave", self.operations())
        self.assertIn("302", self.evidence())

    def test_wrong_mac_prevents_wizard_even_if_device_id_matches(self) -> None:
        self.info = identity_response(mac="aa:bb:cc:dd:ee:01")
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("DEVICE_ADDR", self.evidence())
        self.assertEqual([LAN, LAN, LAN, INFO, LAN], [request.url for request in self.requests])

    def test_bad_wizard_status_fails_even_if_the_title_is_present(self) -> None:
        self.wizard_status = 503
        self.assertEqual(1, self.execute("--live"))
        self.assertIn("received 503", self.evidence())
        self.assertIn("leave", self.operations())

    def test_final_lease_is_rechecked_after_the_wizard_response(self) -> None:
        self.final_lease = "10.10.0.8"
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("DHCP lease changed during", self.evidence())
        self.assertIn("leave", self.operations())
        self.assertEqual(3, self.operations().count("lease"))

    def test_evidence_write_failure_still_releases_and_verifies_recovery(self) -> None:
        record: Callable[[validator.EvidenceLog, requests.PreparedRequest], None] = (
            validator.EvidenceLog.write_http_request
        )

        def write(log: validator.EvidenceLog, request: requests.PreparedRequest) -> None:
            if request.url == INFO:
                raise OSError("log interrupted")
            record(log, request)

        with mock.patch.object(validator.EvidenceLog, "write_http_request", new=write):
            self.assertEqual(2, self.execute("--live"))
        self.assertEqual([LAN, LAN, LAN, LAN], [request.url for request in self.requests])
        self.assertIn("leave", self.operations())
        self.assertIn("Two completed scans", self.evidence())
        self.assertIn("OVERALL VERDICT: ERROR", self.evidence())

    def test_wizard_failure_survives_successful_recovery(self) -> None:
        self.wizard = b"<title>Some other page</title>"
        self.assertEqual(1, self.execute("--live"))
        self.assertEqual("target", self.operations()[-1])
        self.assertIn("OVERALL VERDICT: FAIL", self.evidence())
        self.assertTrue(self.output[-1].startswith("FAIL  Validation failed"))
        self.assertNotIn("PASS  Validation complete", self.output)

    def test_changed_lease_blocks_hotspot_traffic(self) -> None:
        self.responses["lease"] = "10.10.0.4"
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual([LAN, LAN, LAN, LAN], [request.url for request in self.requests])
        self.assertIn("leave", self.operations())
        self.assertIn("lease changed", self.evidence())

    def test_interrupted_reservation_reports_unverified_cleanup_before_prompt(self) -> None:
        self.responses["reserve"] = KeyboardInterrupt()
        self.assertEqual(2, self.execute("--live", "--case", "cancel"))
        self.assertEqual(["hello", "reserve"], self.operations()[-2:])
        self.assertEqual(3, self.routes.call_count)  # Baseline, reservation preflight and cleanup.
        self.channels[-1].__exit__.assert_called_once()
        self.prompt.assert_not_called()
        self.assertIn("radio restoration unverified", self.output[-2])
        self.assertIn("KeyboardInterrupt", self.evidence())
        self.assertNotIn("PASS  Cancellation", self.evidence())

    def test_lost_hotspot_reservation_reply_stops_without_a_recovery_visit(self) -> None:
        def lose_reservation(_message: str) -> str:
            self.responses["reserve"] = TimeoutError()
            return ""

        self.prompt.side_effect = lose_reservation
        self.assertEqual(2, self.execute("--live", "--case", "hotspot"))
        self.assertEqual(["hello", "reserve"], self.operations()[-2:])
        self.assertEqual(2, self.operations().count("reserve"))
        self.assertEqual(1, self.operations().count("take"))
        self.assertEqual([LAN, LAN], [request.url for request in self.requests])
        self.assertFalse(self.clock.sleeps)
        self.assertIn("radio restoration unverified", self.output[-2])
        self.assertIn("reserve (TimeoutError)", self.evidence())

    def test_lost_scan_response_is_not_a_successful_cancellation(self) -> None:
        self.scans = [ConnectionResetError()]
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual("scan", self.operations()[-1])
        self.assertIn("RadioCleanupError", self.evidence())
        self.prompt.assert_not_called()

    def test_missing_close_after_join_blocks_another_takeover(self) -> None:
        def lose_close(_message: str) -> str:
            self.responses["close"] = TimeoutError()
            return ""

        self.prompt.side_effect = lose_close
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(["leave", "close"], self.operations()[-2:])
        self.assertFalse(self.clock.sleeps)
        self.assertIn("radio restoration unverified", "\n".join(self.output))
        self.assertIn("Check the station", self.output[-1])

    def test_recovery_error_preserves_wizard_failure(self) -> None:
        self.wizard = b"missing"
        self.scans = [None, MATCH, MATCH]
        self.assertEqual(2, self.execute("--live"))
        log: str = self.evidence()
        self.assertIn("FAIL  Setup wizard missing", log)
        self.assertIn("hotspot expiry and LAN recovery failed", log)
        self.assertIn("OVERALL VERDICT: ERROR", log)

    def test_interrupted_exchange_does_not_reuse_station_or_consume_an_ack(self) -> None:
        self.scans = [None, KeyboardInterrupt()]
        self.assertEqual(2, self.execute("--live"))
        self.assertEqual(["take", "scan"], self.operations()[-2:])
        self.assertEqual(2, self.operations().count("take"))
        self.assertIn("Unverified restoration", self.evidence())
        self.assertFalse(self.clock.sleeps)

    def test_interrupted_scan_resets_closure_count_and_absent_scan_retries_before_join(self) -> None:
        self.scans = [None, None, MATCH, None, {"scan_error": "incomplete"}, None, None]
        self.assertEqual(0, self.execute("--live", "--case", "hotspot"))
        self.station.assert_not_called()
        self.assertEqual(7, self.operations().count("scan"))
        self.assertNotIn("Cancellation and radio cleanup", self.evidence())
        self.assertEqual([], self.scans)

    def test_missing_hotspot_times_out_without_joining(self) -> None:
        self.scans = [None] * 58
        self.assertEqual(2, self.execute("--live"))
        self.assertNotIn("join", self.operations())
        self.assertIn("scan deadline", self.evidence())
        self.assertEqual(121, self.clock.elapsed)

    def test_closure_needs_two_absences_and_checks_lan_on_error(self) -> None:
        self.scans = [None, MATCH, None, MATCH]
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("still active", self.evidence())
        self.assertEqual("target", self.operations()[-1])

    def test_changed_route_after_prompt_prevents_another_takeover(self) -> None:
        def change_route(_message: str) -> str:
            self.lan_route["table"] = 100
            return ""

        self.prompt.side_effect = change_route
        self.assertEqual(2, self.execute("--live"))
        self.assertNotIn("join", self.operations())
        self.assertEqual(1, self.operations().count("take"))
        self.assertIn("changed between", self.evidence())
        self.assertFalse(self.clock.sleeps)

    def test_lan_recovery_retries_transient_failures(self) -> None:
        def interrupt_lan(_message: str) -> str:
            self.lan_errors = 2
            return ""

        self.prompt.side_effect = interrupt_lan
        self.assertEqual(0, self.execute("--live"))
        self.assertEqual([65, 1, 1, 1], self.clock.sleeps)
        self.assertEqual(6, [request.url for request in self.requests].count(LAN))

    def test_lan_recovery_timeout_is_bounded_and_prevents_pass(self) -> None:
        def lose_lan(_message: str) -> str:
            self.lan_errors = 100
            return ""

        self.prompt.side_effect = lose_lan
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("Gateway did not return", self.evidence())
        self.assertEqual(121, self.clock.elapsed)

    def test_unverified_neighbor_cannot_pass_after_successful_hotspot(self) -> None:
        def change_neighbor(_message: str) -> str:
            self.responses["target"] = "02:aa:bb:cc:dd:ef"
            return ""

        self.prompt.side_effect = change_neighbor
        self.assertEqual(2, self.execute("--live"))
        self.assertIn("neighbor changed", self.evidence())
        self.assertIn("OVERALL VERDICT: ERROR", self.evidence())


if __name__ == "__main__":
    unittest.main()
