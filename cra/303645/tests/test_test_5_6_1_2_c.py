"""Offline runner checks for 5.6-1-2 c; these do not establish DUT compliance."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, cast
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import requests
from Crypto.Cipher import AES
from Crypto.Cipher._mode_cbc import CbcMode
from Crypto.PublicKey import ECC
from Crypto.Util.Padding import unpad

import test_5_6_1_2_c as target
import wps_observation as wps
from lib.config import FACTORY_RESET_MESSAGE, default_config_values
from lib.gateway import GatewayCfgDesc, GatewayCfgLanAuthType, GatewayClient
from lib.http_api import HttpHeader, HttpMethod
from lib.models import DutConfig, ProgressReporter, RunResult
from lib.netscan import DatagramSocket, ExtraportsGroup, PortObservation, ResolveRecords, ScanProgress, ScanResult
from test_support.fake_gateway import DefaultAuthGateway, FakeResponse, FakeSession, RecordedRequest
from wps_observation import run_tool

CONFIG: DutConfig = DutConfig("00:11:22:33:44:55:66:77", "AA:BB:CC:DD:EE:FF", "gateway.local")
NOW: datetime = datetime(2026, 9, 23, 5, 0, tzinfo=timezone.utc)


class ScanGateway(DefaultAuthGateway):
    def __init__(self) -> None:
        super().__init__(CONFIG)
        self.fields: dict[str, Any] = json.loads(json.dumps(default_config_values(target.DEFAULT_FIELDS)))
        self.fields.update({"mqtt_prefix": f"ruuvi/{CONFIG.gw_mac}/", "mqtt_client_id": CONFIG.gw_mac})
        self.mac: Any = CONFIG.gw_mac
        self.include_mac: bool = True
        self.login_status: int | None = None
        self.fail_restore: bool = False
        self.side_effect: bool = False
        self.lose_change_response: bool = False

    def _config_response(self) -> FakeResponse:
        payload: dict[str, Any] = dict(self.fields)
        if self.include_mac:
            payload[GatewayCfgDesc.GW_MAC] = self.mac
        return FakeResponse(200, payload)

    def _auth_response(self, session: FakeSession, method: str,
                       headers: Mapping[str, str], body: Any) -> FakeResponse:
        response: FakeResponse = super()._auth_response(session, method, headers, body)
        if self.login_status is not None and method == HttpMethod.POST:
            response.status_code = self.login_status
        return response

    def _apply_config(self, body: dict[str, str]) -> None:
        super()._apply_config(body)
        # gw_cfg_json_parse_mqtt resets these on every partial POST.
        self.fields.update({
            "mqtt_data_format": body.get("mqtt_data_format", "ruuvi_raw"),
            "mqtt_prefix": body.get("mqtt_prefix") or f"ruuvi/{CONFIG.gw_mac}/",
            "mqtt_client_id": body.get("mqtt_client_id") or CONFIG.gw_mac,
        })
        if self.fields["scan_default"]:
            self.fields.update(default_config_values((
                "scan_default", "scan_coded_phy", "scan_1mbit_phy", "scan_2mbit_phy",
                "scan_channel_37", "scan_channel_38", "scan_channel_39",
            )))
        value: str | None = body.get("ntp_server1")
        if value is not None and not (self.fail_restore and value == "time.google.com"):
            self.fields["ntp_server1"] = value
        if self.side_effect and value == "192.0.2.20":
            self.fields["use_mqtt"] = True

    def _response_override(self, session: FakeSession, call: RecordedRequest) -> FakeResponse | None:
        if self.lose_change_response and call.method == HttpMethod.POST and call.body == {
            "ntp_server1": "192.0.2.20",
        }:
            self.lose_change_response = False
            self._apply_config(call.body)
            raise requests.Timeout("response lost after change applied")
        return super()._response_override(session, call)


class FakeNmap:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.tcp_open: set[int] = {80}
        self.udp_open: set[int] = {5353}
        self.udp_ambiguous: dict[int, str] = {}
        self.port_history: dict[tuple[str, str, int], list[str]] = {}
        self.targeted_states: dict[int, str] = {}
        self.tcp_filtered_count: int = 0
        self.http_filtered: bool = False
        self.fail_udp: bool = False
        self.incomplete_udp: bool = False
        self.version: str = "Nmap version 7.95 ( https://nmap.org )"
        self.http_service: str = "http"
        self.http_methods: dict[str, str | None] = {}
        self.unstable_tcp: bool = False
        self.failed_confirmation: tuple[str, int] | None = None
        self.udp_xml_layout: str = "compact_closed"
        self.last_xml: str = ""

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(tuple(command))
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, stdout=self.version, stderr="")
        if "-oX" in command and command[command.index("-oX") + 1] == "-":
            return subprocess.CompletedProcess(command, 0, stdout="<nmaprun/>", stderr="")
        protocol: str = "tcp" if "-sT" in command else "udp"
        if protocol == "udp" and self.fail_udp:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        specification: str = command[command.index("-p") + 1]
        full: bool = specification == target.PORTS
        ports: set[int] = set(range(1, 65536)) if full else {int(value) for value in specification.split(",")}
        if not full and self.failed_confirmation and self.failed_confirmation[0] == protocol \
                and self.failed_confirmation[1] in ports:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        open_ports: set[int] = (self.tcp_open if protocol == "tcp" else self.udp_open) & ports
        if protocol == "tcp" and not full and self.unstable_tcp:
            open_ports = set()
        ambiguous: dict[int, str] = (
            {port: state for port, state in self.udp_ambiguous.items() if port in ports and port not in open_ports}
            if protocol == "udp" and full else {}
        )
        port: int
        state: str
        if protocol == "udp" and len(ports) == 1:
            port = int(specification)
            state = self.targeted_states.get(port, "open" if port in open_ports else "closed")
            open_ports = {port} if state == "open" else set()
            ambiguous = {port: state} if state in {"open|filtered", "closed|filtered", "filtered"} else {}
        if protocol == "tcp" and self.http_filtered:
            open_ports.discard(80)
            ambiguous[80] = "filtered"
        host: str
        transport: str
        history: list[str]
        for (host, transport, port), history in self.port_history.items():
            if host != command[-1] or transport != protocol or port not in ports:
                continue
            state = history.pop(0)
            open_ports.discard(port)
            ambiguous.pop(port, None)
            if state == "open":
                open_ports.add(port)
            elif state != "closed":
                ambiguous[port] = state
        remaining: set[int] = ports - open_ports - ambiguous.keys()
        method: str | None = self.http_methods.get(command[-1], "probed")
        attribute: str = f' method="{method}"' if method is not None else ""
        http: str = f'<service name="{self.http_service}"{attribute}/>'
        unknown: str = '<service name="unknown"/>'
        explicit: str = "".join(
            f'<port protocol="{protocol}" portid="{port}"><state state="open" reason="response"/>'
            f'{http if protocol == "tcp" and port == 80 else unknown}</port>'
            for port in sorted(open_ports)
        )
        explicit += "".join(
            f'<port protocol="{protocol}" portid="{port}"><state state="{state}" reason="no-response"/></port>'
            for port, state in sorted(ambiguous.items())
        )
        extras: str = f'<extraports state="closed" count="{len(remaining)}"/>' if remaining else ""
        if protocol == "udp" and full and self.udp_xml_layout == "enumerated":
            # Nmap -d3 disables isIgnoredState, including for closed ports.
            explicit += "".join(
                f'<port protocol="udp" portid="{port}"><state state="closed" reason="port-unreach"/></port>'
                for port in sorted(remaining)
            )
            extras = ""
        elif protocol == "udp" and full and self.udp_xml_layout == "compressed_ambiguous":
            # Model an unsupported wrapper/build that ignores -d3 and compresses ambiguity.
            explicit = "".join(
                f'<port protocol="udp" portid="{port}"><state state="open" reason="response"/></port>'
                for port in sorted(open_ports)
            )
            for state in sorted(set(ambiguous.values())):
                extras += f'<extraports state="{state}" count="{sum(value == state for value in ambiguous.values())}"/>'
        if protocol == "tcp" and full and self.tcp_filtered_count:
            extras = (f'<extraports state="closed" count="{len(remaining) - self.tcp_filtered_count}"/>'
                      f'<extraports state="filtered" count="{self.tcp_filtered_count}"/>')
        xml: str = (
            f'<nmaprun><scaninfo protocol="{protocol}" services="{specification}" '
            f'numservices="{len(ports)}"/><host><status state="up"/><ports>{extras}{explicit}'
            f'</ports></host><runstats><finished exit="{"error" if protocol == "udp" and self.incomplete_udp else "success"}"/>'
            '</runstats></nmaprun>'
        )
        Path(command[command.index("-oX") + 1]).write_text(xml, encoding="utf-8")
        self.last_xml = xml
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


class FakeMdnsSocket(DatagramSocket):
    def __init__(self) -> None:
        self.answer: bool = True
        self.destination: tuple[str, int] | None = None
        self.closed: bool = False

    def settimeout(self, timeout: float) -> None:
        if timeout != target.MDNS_TIMEOUT:
            raise AssertionError("wrong mDNS timeout")

    def sendto(self, data: bytes, address: tuple[str, int]) -> int:
        self.destination = address
        return len(data)

    def recvfrom(self, size: int) -> tuple[bytes, tuple[str, int]]:
        if not self.answer:
            raise socket.timeout()
        response: bytes = (
            b"\x00\x00\x84\x00\x00\x00\x00\x01\x00\x00\x00\x00"
            b"\x09_services\x07_dns-sd\x04_udp\x05local\x00\x00\x0c\x00\x01"
            b"\x00\x00\x00\x01\x00\x12\x05_http\x04_tcp\x05local\x00"
        )
        return response, self.destination or ("192.0.2.10", 5353)

    def close(self) -> None:
        self.closed = True


class FakeNtpCapture:
    def __init__(self, gateway: ScanGateway) -> None:
        self.gateway: ScanGateway = gateway
        self.source_port: int = 62922
        self.started: bool = False
        self.stopped: bool = False
        self.fail_start: bool = False
        self.fail_collect: bool = False
        self.dut_ip: str = ""
        self.host_ip: str = ""

    def start(self, dut_ip: str, host_ip: str) -> tuple[str, ...]:
        if self.fail_start:
            raise target.ScanError("tcpdump did not start")
        if self.gateway.fields["ntp_server1"] != "time.google.com":
            raise AssertionError("capture must start before changing ntp_server1")
        self.started = True
        self.dut_ip = dut_ip
        self.host_ip = host_ip
        return "/usr/bin/tcpdump", "-i", "any", "-nn", "-c", "1"

    def collect(self, timeout: float) -> target.NtpCaptureResult:
        if timeout != target.NTP_REQUEST_TIMEOUT:
            raise AssertionError("wrong NTP capture timeout")
        if self.gateway.fields["ntp_server1"] != self.host_ip:
            raise AssertionError("capture must follow the NTP configuration change")
        if self.fail_collect:
            raise target.ScanError("no NTP request captured")
        return target.NtpCaptureResult(
            self.source_port,
            f"IP {self.dut_ip}.{self.source_port} > {self.host_ip}.123: NTPv4, Client", "",
        )

    def stop(self) -> None:
        self.stopped = True


@dataclass(frozen=True)
class WireRequest:
    scheme: str
    method: str
    path: str
    body: Any
    session: int
    allow_redirects: bool
    cookie: str | None


class ScanSession(FakeSession):
    def __init__(self, gateway: ScanGateway, wire_calls: list[WireRequest], wire_hosts: list[str]) -> None:
        super().__init__(gateway)
        self.wire_calls: list[WireRequest] = wire_calls
        self.wire_hosts: list[str] = wire_hosts

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> FakeResponse:
        url: str = request.url or ""
        self.wire_hosts.append(urlsplit(url).hostname or "")
        body: Any = json.loads(request.body) if request.body else None
        self.wire_calls.append(WireRequest(
            urlsplit(url).scheme, request.method or "", urlsplit(url).path, body,
            self.number, bool(kwargs["allow_redirects"]), request.headers.get("Cookie"),
        ))
        return super().send(request, **kwargs)


class NetworkInterfaceRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory: Path = Path(self.temp.name)
        self.directory.joinpath(".env").write_text(
            f"gw_id={CONFIG.gw_id}\ngw_mac={CONFIG.gw_mac}\ngw_hostname={CONFIG.gw_hostname}\n",
            encoding="utf-8",
        )
        self.ixit_directory: Path = self.directory / "ixit"
        self.ixit_directory.mkdir()
        self.ixit_text: str = Path(__file__).resolve().parents[1].joinpath("ixit_28-LogIntf.md").read_text(encoding="utf-8")
        (self.ixit_directory / "ixit_28-LogIntf.md").write_text(self.ixit_text, encoding="utf-8")
        self.gateway: ScanGateway = ScanGateway()
        self.nmap: FakeNmap = FakeNmap()
        self.nmap.udp_ambiguous[62922] = "closed|filtered"
        self.mdns: FakeMdnsSocket = FakeMdnsSocket()
        self.ntp_capture: FakeNtpCapture = FakeNtpCapture(self.gateway)
        self.lines: list[str] = []
        self.wire_calls: list[WireRequest] = []
        self.wire_hosts: list[str] = []

    def execute(self, *, privilege: bool = True, executable: bool = True,
                resolvable: bool = True, addresses: tuple[str, ...] = ("192.0.2.10",),
                wps_settings: Path | None = None) -> RunResult:
        def resolve(_host: str, _port: int | None, **_kwargs: Any) -> ResolveRecords:
            if not resolvable:
                raise OSError("name not found")
            records: ResolveRecords = []
            address: str
            for address in addresses:
                records.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)))
            return records

        def single_transport(config: DutConfig, _log: target.RecoveryEvidence, _progress: ProgressReporter,
                             _report: Callable[[str], None],
                             make_scan: Callable[[DutConfig], target.FunctionalTest_5_6_1_2_c],
                             _sessions: Callable[[], requests.Session]) -> target.FunctionalTest_5_6_1_2_c:
            scan: target.FunctionalTest_5_6_1_2_c = make_scan(config)
            scan.wps_settings = wps_settings
            return scan

        # Exercise the scan in isolation without exposing a live option to bypass the DUT control.
        with patch("test_5_6_1_2_c.InitializedBench", side_effect=single_transport), \
                patch.object(target, "BENCH_STEPS", target.TOTAL_STEPS):
            return target.execute_test_5_6_1_2_c(
                self.directory, session_factory=lambda: ScanSession(self.gateway, self.wire_calls, self.wire_hosts),
                runner=self.nmap, resolver=resolve, socket_factory=lambda family, kind: self.mdns,
                find_executable=lambda name: "/usr/bin/nmap" if executable else None,
                local_ip=lambda dut_ip: "192.0.2.20", capture_factory=lambda: self.ntp_capture,
                privilege=lambda: privilege, clock=lambda: 1.0, ixit_directory=self.ixit_directory,
                now=lambda: NOW, output=self.lines.append,
            )

    def evidence(self) -> str:
        logs: list[Path] = list(self.directory.joinpath("logs").glob("test_5_6_1_2_c_*.log"))
        self.assertEqual(1, len(logs))
        return logs[0].read_text(encoding="utf-8")

    def test_clean_full_scan_and_exact_authenticated_order(self) -> None:
        self.assertEqual("1-65535", target.PORTS)
        self.assertEqual((7, 40), target.NMAP_MIN_VERSION)
        self.assertGreater(target.UDP_HOST_TIMEOUT, target.TCP_HOST_TIMEOUT)
        self.assertEqual(1, target.MAX_RETRIES)
        self.assertEqual(16, len(target.EXPECTED_INTERFACES))
        self.assertEqual(16, len({entry.ixit_28 for entry in target.EXPECTED_INTERFACES}))
        before: dict[str, Any] = dict(self.gateway.fields)
        result: RunResult = self.execute()
        self.assertEqual(before, self.gateway.fields)
        self.assertEqual(("PASS", 0), (result.verdict, result.exit_code))
        self.assertEqual({"PASS"}, set(result.outcomes.values()))
        ha1: str = hashlib.md5(f"Admin:Ruuvi Gateway:{CONFIG.gw_id}".encode()).hexdigest()
        password_response: str = hashlib.sha256(f"challenge-1-1:{ha1}".encode()).hexdigest()
        restore_response: str = hashlib.sha256(f"challenge-2-1:{ha1}".encode()).hexdigest()
        self.assertEqual([
            WireRequest("http", "GET", "/auth", None, 1, False, None),
            WireRequest("http", "POST", "/auth", {"login": "Admin", "password": password_response},
                        1, False, "RUUVISESSION=session-1"),
            WireRequest("http", "GET", "/ruuvi.json", None, 1, False, "RUUVISESSION=session-1"),
            WireRequest("http", "GET", "/ruuvi.json", None, 1, False, "RUUVISESSION=session-1"),
            WireRequest("http", "POST", "/ruuvi.json", {"ntp_server1": "192.0.2.20"},
                        1, False, "RUUVISESSION=session-1"),
            WireRequest("http", "GET", "/ruuvi.json", None, 1, False, "RUUVISESSION=session-1"),
            WireRequest("http", "GET", "/auth", None, 2, False, None),
            WireRequest("http", "POST", "/auth", {"login": "Admin", "password": restore_response},
                        2, False, "RUUVISESSION=session-2"),
            WireRequest("http", "POST", "/ruuvi.json", {"ntp_server1": "time.google.com"},
                        2, False, "RUUVISESSION=session-2"),
            WireRequest("http", "GET", "/ruuvi.json", None, 2, False, "RUUVISESSION=session-2"),
        ], self.wire_calls)
        self.assertEqual([("tcp", target.PORTS), ("udp", target.PORTS)], [
            ("tcp" if "-sT" in call else "udp", call[call.index("-p") + 1])
            for call in self.nmap.calls if "-p" in call
        ])
        tcp_command: tuple[str, ...] = self.nmap.calls[1]
        udp_command: tuple[str, ...] = self.nmap.calls[2]
        self.assertTrue({"-sT", "-Pn", "-n", "--reason", "-sV", "-oX"}.issubset(tcp_command))
        self.assertTrue({"-sU", "-Pn", "-n", "--reason", "-sV", "--defeat-icmp-ratelimit",
                         "-oX"}.issubset(udp_command))
        self.assertEqual(f"{target.UDP_HOST_TIMEOUT}s", udp_command[udp_command.index("--host-timeout") + 1])
        self.assertEqual(f"{target.MAX_RETRIES:d}", udp_command[udp_command.index("--max-retries") + 1])
        self.assertEqual(("192.0.2.10", 5353), self.mdns.destination)
        self.assertTrue(self.mdns.closed)
        self.assertTrue(self.ntp_capture.started)
        self.assertTrue(self.ntp_capture.stopped)
        self.assertEqual("time.google.com", self.gateway.fields["ntp_server1"])
        evidence: str = self.evidence()
        self.assertIn("EXPECTED IXIT 28 / IXIT 15 INTERFACE MODEL", evidence)
        self.assertIn("hotspot DNS/DHCP servers on UDP 53/67/68 inactive", evidence)
        self.assertIn("COVERAGE LIMITATION", evidence)
        self.assertIn("LogIntf-WiFi-WPS-Client", evidence)
        self.assertIn("NOT OBSERVED / OUT OF SCOPE", evidence)
        self.assertIn("WPS inactivity is unverified", evidence)
        self.assertIn("FINAL CHECK RESULT", evidence)
        self.assertIn('"only_sntp_source_is_closed_filtered": true', evidence)
        self.assertIn('"full_baseline_verified": true', evidence)
        self.assertIn("OVERALL VERDICT: PASS", evidence)
        progress: list[str] = [line for line in self.lines if line.startswith("[Step ")]
        expected_phases: tuple[str, ...] = (
            "Loading and validating .env",
            "Resolving DUT LAN IPv4 address",
            "Checking nmap version and UDP privilege",
            "Authenticating and checking factory-default identity and configuration",
            "Scanning full TCP range and confirming unexpected listeners",
            "Starting tcpdump for the gateway NTP client request",
            "Temporarily setting ntp_server1 and capturing its UDP source port",
            "Scanning full privileged UDP range",
            "Probing documented mDNS responder",
            "Confirming UDP listeners and hotspot-server disablement",
            "Comparing confirmed sockets with enabled IXIT 28 entries",
            "Restoring and verifying the original NTP configuration",
        )
        self.assertEqual([
            f"[Step {index} out of 12] {phase}" for index, phase in enumerate(expected_phases, 1)
        ], progress)
        self.assertEqual(progress, [line.split("] ", 1)[1] for line in evidence.splitlines()
                                    if "] [Step " in line])
        self.assertIn("Overall verdict: PASS", self.lines)

    def test_wps_outcomes_are_separate_from_lan_and_restoration(self) -> None:
        outcome: str
        for outcome in ("PASS", "FAIL", "ERROR"):
            with self.subTest(wps=outcome):
                self.setUp()
                with patch.object(wps, "observe_wps", return_value=(outcome, "radio result")):
                    result: RunResult = self.execute(wps_settings=self.directory / "wps.json")
                self.assertEqual("PASS", result.outcomes["LAN"])
                self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
                self.assertEqual(outcome, result.outcomes["WPS"])
                self.assertEqual(outcome, result.verdict)
                self.assertIn("LAN verdict: PASS", self.lines)
                self.assertIn(f"WPS verdict: {outcome} (radio result)", self.lines)

    def test_missing_control_settings_leave_lan_pass_intact(self) -> None:
        result: RunResult = self.execute(wps_settings=self.directory / "absent.json")
        self.assertEqual(("PASS", "ERROR", 2), (result.outcomes["LAN"], result.outcomes["WPS"], result.exit_code))

    def test_wps_cannot_run_before_dut_identity_validation(self) -> None:
        self.gateway.include_mac = False
        with patch.object(wps, "observe_wps") as observe:
            result: RunResult = self.execute(wps_settings=self.directory / "wps.json")
        observe.assert_not_called()
        self.assertEqual(("ERROR", "NOT RUN"), (result.outcomes["LAN"], result.outcomes["WPS"]))

    def test_enumerated_full_range_udp_xml_supports_exact_sntp_coverage(self) -> None:
        self.nmap.udp_xml_layout = "enumerated"
        before: dict[str, Any] = dict(self.gateway.fields)
        result: RunResult = self.execute()
        self.assertEqual(("PASS", 0), (result.verdict, result.exit_code))
        self.assertEqual("PASS", result.outcomes["UDP coverage"])
        self.assertEqual(before, self.gateway.fields)
        udp_command: tuple[str, ...] = self.nmap.calls[2]
        self.assertIn("-d3", udp_command)
        self.assertEqual("1-65535", udp_command[udp_command.index("-p") + 1])
        evidence: str = self.evidence()
        self.assertIn('portid="1"', evidence)
        self.assertIn('portid="65535"', evidence)
        self.assertIn('"unresolved_open_filtered_count": 0', evidence)

    def test_compressed_full_range_udp_ambiguity_aborts_and_restores(self) -> None:
        self.nmap.udp_xml_layout = "compressed_ambiguous"
        self.nmap.udp_ambiguous.update({
            port: "open|filtered" for port in range(1, 65536) if port not in {5353, 62922}
        })
        before: dict[str, Any] = dict(self.gateway.fields)
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["UDP coverage"])
        self.assertEqual("NOT RUN", result.outcomes["hotspot servers disabled"])
        self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
        self.assertEqual(before, self.gateway.fields)
        self.assertIn("nmap did not enumerate indeterminate port states with -d3", self.evidence())
        self.assertIn('<extraports state="open|filtered" count="65533"/>', self.nmap.last_xml)
        self.assertEqual(3, len(self.nmap.calls))

    def test_mixed_scan_counts_cannot_hide_unresolved_open_filtered_ports(self) -> None:
        hidden_count: int
        for hidden_count in (0, 2):
            with self.subTest(hidden_count=hidden_count):
                self.setUp()
                # Independently authored acquisition result: 53 is resolved by a targeted
                # probe, but omitted IDs in mixed groups cannot be attributed to that probe.
                scan: ScanResult = ScanResult(
                    open_ports=frozenset({5353}), closed_ports=frozenset(), filtered_ports=frozenset(),
                    closed_count=65533 - max(1, hidden_count), filtered_count=0,
                    open_filtered=frozenset({53}) if hidden_count == 0 else frozenset(),
                    open_filtered_count=1 if hidden_count == 0 else hidden_count,
                    closed_filtered=frozenset({62922}), closed_filtered_count=1,
                    raw_xml="independently authored mixed-group acquisition result", elapsed=1.0,
                    command=("nmap", "-sU", "-p", "1-65535"),
                    observations=(PortObservation(5353, "open", "mdns", "", "response"),
                                  PortObservation(62922, "closed|filtered", "", "", "no-response")) + (
                        (PortObservation(53, "open|filtered", "domain", "", "no-response"),)
                        if hidden_count == 0 else ()
                    ),
                    extraports=(ExtraportsGroup("closed", 65533 - max(1, hidden_count)),) + (
                        (ExtraportsGroup("open|filtered", hidden_count),) if hidden_count else ()
                    ),
                )
                real_scan: Callable[..., ScanResult] = target.run_udp_scan

                def acquire(ip: str, ports: str, *, scan_result: ScanResult = scan,
                            scan_function: Callable[..., ScanResult] = real_scan, **kwargs: Any) -> ScanResult:
                    return scan_result if ports == "1-65535" else scan_function(ip, ports, **kwargs)

                with patch("test_5_6_1_2_c.run_udp_scan", side_effect=acquire):
                    result: RunResult = self.execute()
                expected: str = "PASS" if hidden_count == 0 else "ERROR"
                self.assertEqual(expected, result.verdict)
                self.assertEqual(expected, result.outcomes["UDP coverage"])
                self.assertEqual("PASS", result.outcomes["hotspot servers disabled"])
                self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
                evidence: str = self.evidence()
                self.assertIn(f'"unresolved_open_filtered_count": {hidden_count}', evidence)
                if hidden_count:
                    self.assertIn("2 unresolved open|filtered", "\n".join(self.lines))

    def test_env_mac_case_does_not_change_device_derived_mqtt_defaults(self) -> None:
        spelling: str
        for spelling in (CONFIG.gw_mac.lower(), "Aa:bB:Cc:dD:eE:Ff"):
            with self.subTest(spelling=spelling):
                self.setUp()
                self.directory.joinpath(".env").write_text(
                    f"gw_id={CONFIG.gw_id}\ngw_mac={spelling}\ngw_hostname={CONFIG.gw_hostname}\n",
                    encoding="utf-8",
                )
                before: dict[str, Any] = dict(self.gateway.fields)
                result: RunResult = self.execute()
                self.assertEqual("PASS", result.verdict)
                self.assertIsNone(result.recovery_message)
                self.assertEqual(before, self.gateway.fields)

    def test_multiple_dns_addresses_keep_http_and_scans_on_verified_target(self) -> None:
        # An independently resolved hostname could select the second, unverified device.
        # The HTTP transport must receive the selected literal and never resolve that name.
        client_factory: MagicMock
        with patch.object(target.socket, "getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")), \
                patch("test_5_6_1_2_c.GatewayClient", wraps=GatewayClient) as client_factory:
            result: RunResult = self.execute(addresses=("192.0.2.10", "192.0.2.99"))
        client_factory.assert_called_once()
        self.assertEqual("http://192.0.2.10", client_factory.call_args[0][0].base_url)
        self.assertEqual(CONFIG.gw_mac, client_factory.call_args[0][0].gw_mac)
        self.assertEqual("PASS", result.verdict)
        self.assertEqual(["192.0.2.10"] * 10, self.wire_hosts)
        commands: list[tuple[str, ...]] = [call for call in self.nmap.calls if "-p" in call]
        self.assertEqual(2, len(commands))
        self.assertEqual(["192.0.2.10"] * 2, [call[-1] for call in commands])
        self.assertEqual("192.0.2.10", self.ntp_capture.dut_ip)
        self.assertEqual(("192.0.2.10", 5353), self.mdns.destination)
        self.assertIn('"configured_hostname": "gateway.local"', self.evidence())
        self.assertIn('"base_url": "http://192.0.2.10"', self.evidence())
        self.assertIn("192.0.2.99", self.evidence())

    def test_missing_ixit_declaration_aborts_before_scan_or_mutation(self) -> None:
        (self.ixit_directory / "ixit_28-LogIntf.md").write_text("15 declared interfaces\n", encoding="utf-8")
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.verdict)
        self.assertEqual("ERROR", result.outcomes["IXIT declaration prerequisite"])
        self.assertFalse(any("-sT" in call for call in self.nmap.calls))
        self.assertFalse(self.gateway.config_bodies)
        self.assertFalse(self.ntp_capture.started)
        self.assertIn("IXIT documentation gap", self.evidence())

    def test_every_ixit_summary_declaration_is_required_unchanged(self) -> None:
        lines: list[str] = self.ixit_text.splitlines()
        row: str
        variant: str
        for row in lines:
            if not row.startswith("| `LogIntf-"):
                continue
            for variant in ("missing", "renamed", "port", "protocol", "access", "status", "duplicate"):
                with self.subTest(interface=row.split("|")[1], variant=variant):
                    self.setUp()
                    cells: list[str] = row.split("|")
                    if variant == "missing":
                        replacement: str = ""
                    elif variant == "duplicate":
                        replacement = f"{row}\n{row}"
                    else:
                        index: int = {"renamed": 1, "port": 2, "protocol": 3, "access": 4, "status": 5}[variant]
                        cells[index] = " changed "
                        replacement = "|".join(cells)
                    changed: str = self.ixit_text.replace(row, replacement)
                    (self.ixit_directory / "ixit_28-LogIntf.md").write_text(changed, encoding="utf-8")
                    result: RunResult = self.execute()
                    self.assertEqual("ERROR", result.verdict)
                    self.assertEqual("ERROR", result.outcomes["IXIT declaration prerequisite"])
                    self.assertFalse(any("-sT" in call for call in self.nmap.calls))
                    self.assertFalse(self.gateway.config_bodies)
                    self.assertFalse(self.ntp_capture.started)

    def test_ixit_prose_cannot_contradict_valid_summary(self) -> None:
        original: str
        changed: str
        for original, changed in (
            ("UDP Port 5353", "UDP Port 5354"),
            ("Enabled in the initialized, network-connected state.", "Disabled."),
            ("runs an mDNS responder", "runs an mDNS client"),
            ("server destination port", "fixed client source port"),
            ("enables WPS automatically", "never enables WPS automatically"),
        ):
            with self.subTest(original=original):
                self.setUp()
                self.assertIn(original, self.ixit_text)
                path: Path = self.ixit_directory / "ixit_28-LogIntf.md"
                path.write_text(self.ixit_text.replace(original, changed), encoding="utf-8")
                result: RunResult = self.execute()
                self.assertEqual("ERROR", result.verdict)
                self.assertEqual("ERROR", result.outcomes["IXIT declaration prerequisite"])
                self.assertFalse(self.gateway.config_bodies)
                self.assertFalse(any("-sT" in call for call in self.nmap.calls))

    def test_ixit_changed_heading_is_rejected_even_with_valid_summary(self) -> None:
        path: Path = self.ixit_directory / "ixit_28-LogIntf.md"
        path.write_text(self.ixit_text.replace(
            "### **ID**: LogIntf-HTTP-Server", "### **ID**: LogIntf-Renamed-Server",
        ), encoding="utf-8")
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.verdict)
        self.assertFalse(self.gateway.config_bodies)
        self.assertFalse(any("-sT" in call for call in self.nmap.calls))

    def test_ixit_heading_alone_cannot_enable_mdns_allowlist(self) -> None:
        path: Path = self.ixit_directory / "ixit_28-LogIntf.md"
        path.write_text("### **ID**: LogIntf-mDNS-Responder\n", encoding="utf-8")
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.verdict)
        self.assertFalse(self.gateway.config_bodies)
        self.assertFalse(any("-sT" in call for call in self.nmap.calls))

    def test_closed_filtered_hotspot_ports_resolved_closed_allow_complete_udp_coverage(self) -> None:
        self.nmap.udp_ambiguous.update({53: "closed|filtered", 67: "closed|filtered", 68: "closed|filtered"})
        result: RunResult = self.execute()
        self.assertEqual(("PASS", 0), (result.verdict, result.exit_code))
        self.assertEqual("PASS", result.outcomes["UDP coverage"])
        self.assertEqual("PASS", result.outcomes["hotspot servers disabled"])
        evidence: str = self.evidence()
        self.assertIn('"unresolved_closed_filtered_count": 1', evidence)
        self.assertIn('"closed_filtered_count": 4', evidence)
        self.assertIn('"independently_resolved": [', evidence)

    def test_unresolved_closed_filtered_hotspot_port_still_prevents_pass(self) -> None:
        self.nmap.udp_ambiguous[53] = "closed|filtered"
        self.nmap.targeted_states[53] = "closed|filtered"
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.verdict)
        self.assertEqual("ERROR", result.outcomes["UDP coverage"])
        self.assertEqual("ERROR", result.outcomes["hotspot servers disabled"])

    def test_unsafe_mqtt_baselines_are_rejected_before_mutation(self) -> None:
        field: str
        variant: str
        for field in ("mqtt_data_format", "mqtt_prefix", "mqtt_client_id"):
            for variant in ("missing", "custom", "wrong_type"):
                with self.subTest(field=field, variant=variant):
                    self.setUp()
                    if variant == "missing":
                        del self.gateway.fields[field]
                    else:
                        self.gateway.fields[field] = "custom" if variant == "custom" else True
                    before: dict[str, Any] = dict(self.gateway.fields)
                    result: RunResult = self.execute()
                    self.assertEqual("ERROR", result.verdict)
                    self.assertEqual(before, self.gateway.fields)
                    self.assertFalse(self.gateway.config_bodies)
                    self.assertFalse(self.ntp_capture.started)
                    self.assertIn(FACTORY_RESET_MESSAGE, result.recovery_message or "")

    def test_confirmed_failures_survive_later_confirmation_errors(self) -> None:
        scenario: str
        for scenario in ("tcp", "udp", "targeted_hotspot"):
            with self.subTest(scenario=scenario):
                self.setUp()
                checks: tuple[str, str]
                if scenario == "tcp":
                    self.nmap.tcp_open.update({22, 23})
                    self.nmap.failed_confirmation = ("tcp", 23)
                    checks = ("TCP undocumented listeners", "custom telemetry disabled")
                elif scenario == "udp":
                    self.nmap.udp_open.update({53, 9999})
                    self.nmap.failed_confirmation = ("udp", 9999)
                    checks = ("UDP undocumented listeners", "hotspot servers disabled")
                else:
                    self.nmap.udp_ambiguous.update({53: "open|filtered", 67: "open|filtered"})
                    self.nmap.targeted_states[53] = "open"
                    self.nmap.failed_confirmation = ("udp", 67)
                    checks = ("UDP undocumented listeners", "hotspot servers disabled")
                result: RunResult = self.execute()
                self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
                check: str
                for check in checks:
                    self.assertEqual("FAIL", result.outcomes[check])
                    self.assertIn(f"{check} FAIL", self.lines)
                self.assertIn('"result": "FAIL"', self.evidence())
                if scenario != "tcp":
                    self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])

    def test_unexpected_tcp_listener_requires_confirmation(self) -> None:
        self.nmap.tcp_open.add(22)
        result: RunResult = self.execute()
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["TCP undocumented listeners"])
        self.assertEqual("FAIL", result.outcomes["custom telemetry disabled"])
        self.assertIn("undocumented listener FAIL: 22/tcp", "\n".join(self.lines))
        self.assertIn("-p", self.nmap.calls[2])
        self.assertEqual("22", self.nmap.calls[2][self.nmap.calls[2].index("-p") + 1])
        self.assertIn("TCP CONFIRMATION 22", self.evidence())

    def test_udp_listener_and_hotspot_violation(self) -> None:
        self.nmap.udp_open.update({53, 9999})
        result: RunResult = self.execute()
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["UDP undocumented listeners"])
        self.assertEqual("FAIL", result.outcomes["hotspot servers disabled"])
        self.assertIn("transient hotspot server active", self.evidence())
        self.assertIn("9999/udp", "\n".join(self.lines))

    def test_required_listener_failures_and_mdns_ambiguity(self) -> None:
        self.nmap.tcp_open.clear()
        self.nmap.udp_open.clear()
        self.mdns.answer = False
        result: RunResult = self.execute()
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["documented HTTP listener"])
        self.assertEqual("FAIL", result.outcomes["documented mDNS responder"])

    def test_mdns_nonanswer_with_ambiguous_port_is_error(self) -> None:
        self.nmap.udp_open.clear()
        self.nmap.udp_ambiguous[5353] = "open|filtered"
        self.mdns.answer = False
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["documented mDNS responder"])
        self.assertEqual("ERROR", result.outcomes["UDP coverage"])

    def test_mdns_answer_contradicting_closed_scan_is_error(self) -> None:
        self.nmap.udp_open.clear()
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["documented mDNS responder"])

    def test_additional_udp_ambiguity_and_hotspot_ambiguity_are_errors(self) -> None:
        self.nmap.udp_ambiguous[64053] = "closed|filtered"
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["UDP coverage"])
        self.assertIn("64053", self.evidence())
        self.nmap.udp_ambiguous[53] = "open|filtered"
        self.nmap.targeted_states[53] = "open|filtered"
        result = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["hotspot servers disabled"])

    def test_ambiguous_hotspot_port_confirmed_open_is_finding(self) -> None:
        self.nmap.udp_ambiguous[67] = "open|filtered"
        self.nmap.targeted_states[67] = "open"
        result: RunResult = self.execute()
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["hotspot servers disabled"])
        self.assertEqual("FAIL", result.outcomes["UDP undocumented listeners"])

    def test_preconditions_abort_before_scan(self) -> None:
        scenario: str
        for scenario in ("missing", "old", "privilege", "resolve", "bad_default", "bad_mac",
                         "malformed_mac", "login_denied", "basic", "digest"):
            with self.subTest(scenario=scenario):
                self.setUp()
                if scenario == "old":
                    self.nmap.version = "Nmap version 7.39"
                if scenario == "bad_default":
                    self.gateway.fields["use_mqtt"] = True
                if scenario == "bad_mac":
                    self.gateway.mac = "01:02:03:04:05:06"
                if scenario == "malformed_mac":
                    self.gateway.mac = "invalid"
                if scenario == "login_denied":
                    self.gateway.login_status = 401
                if scenario in {"basic", "digest"}:
                    self.gateway.mode = (
                        GatewayCfgLanAuthType.BASIC if scenario == "basic" else GatewayCfgLanAuthType.DIGEST
                    )
                result: RunResult = self.execute(
                    executable=scenario != "missing", privilege=scenario != "privilege",
                    resolvable=scenario != "resolve",
                )
                self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
                self.assertFalse(any("-sT" in call for call in self.nmap.calls))
                if scenario in {"bad_default", "basic", "digest", "login_denied"}:
                    self.assertIn(FACTORY_RESET_MESSAGE, result.recovery_message or "")
                    self.assertIn("USER ACTION REQUIRED", self.evidence())
                if scenario in {"bad_mac", "malformed_mac"}:
                    self.assertIsNone(result.recovery_message)

    def test_unverified_mac_does_not_request_factory_reset(self) -> None:
        self.gateway.include_mac = False
        self.gateway.fields["use_mqtt"] = True
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.verdict)
        self.assertIsNone(result.recovery_message)

    def test_custom_outbound_http_aborts_before_scan_capture_or_mutation(self) -> None:
        field: str
        value: str
        for field, value in (("http_data_format", "ruuvi_decoded"), ("http_auth", "basic")):
            with self.subTest(field=field):
                self.setUp()
                self.gateway.fields[field] = value
                before: dict[str, Any] = dict(self.gateway.fields)
                self.assertIs(True, self.gateway.fields["use_http"])
                self.assertEqual("https://network.ruuvi.com/record", self.gateway.fields["http_url"])
                result: RunResult = self.execute()
                self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
                self.assertEqual("ERROR", result.outcomes["factory-default preflight"])
                self.assertEqual("NOT RUN", result.outcomes["custom telemetry disabled"])
                self.assertFalse(any("-sT" in call or "-sU" in call for call in self.nmap.calls))
                self.assertFalse(self.ntp_capture.started)
                self.assertEqual([
                    ("GET", "/auth"), ("POST", "/auth"), ("GET", "/ruuvi.json"),
                ], [(call.method, call.path) for call in self.wire_calls])
                self.assertEqual(before, self.gateway.fields)
                self.assertIn(FACTORY_RESET_MESSAGE, result.recovery_message or "")

    def test_each_required_default_rejects_missing_and_wrong_typed_values(self) -> None:
        defaults: dict[str, Any] = default_config_values(target.DEFAULT_FIELDS)
        field: str
        expected: Any
        variant: str
        for field, expected in defaults.items():
            for variant in ("missing", "unequal", "wrong_type"):
                with self.subTest(field=field, variant=variant):
                    self.setUp()
                    if variant == "missing":
                        del self.gateway.fields[field]
                    elif variant == "wrong_type":
                        self.gateway.fields[field] = int(expected) if isinstance(expected, bool) else True
                    else:
                        self.gateway.fields[field] = not expected if isinstance(expected, bool) else f"{expected}-other"
                    result: RunResult = self.execute()
                    self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
                    self.assertFalse(any("-sT" in call for call in self.nmap.calls))
                    self.assertIn(FACTORY_RESET_MESSAGE, result.recovery_message or "")

    def test_complete_local_baseline_and_http_evidence_keep_terminal_secret_free(self) -> None:
        secret_url: str = "https://secret-user:secret-password@example.com/record?token=secret-token"
        # An unrelated saved value is not a default-field gate, but must survive scoped NTP writes.
        self.gateway.fields["saved_service_url"] = secret_url
        baseline: dict[str, Any] = dict(self.gateway.fields)
        result: RunResult = self.execute()
        self.assertEqual(("PASS", 0), (result.verdict, result.exit_code))
        self.assertEqual(baseline, self.gateway.fields)
        console: str = "\n".join(self.lines)
        secret: str
        for secret in (secret_url, "secret-user", "secret-password", "secret-token"):
            self.assertNotIn(secret, console)
        evidence: str = self.evidence()
        baseline_lines: list[str] = [line for line in evidence.splitlines()
                                     if "FULL CONFIGURATION BASELINE: " in line]
        self.assertEqual(1, len(baseline_lines))
        self.assertIn(secret_url, baseline_lines[0])
        # Inspect actual serialized HTTP sections, not just the runner's duplicate baseline record.
        responses: list[str] = [block.split("HTTP RESPONSE END", 1)[0]
                               for block in evidence.split("HTTP RESPONSE BEGIN")[1:]]
        self.assertEqual(10, len(responses))
        self.assertEqual(4, sum(secret_url in response for response in responses))
        first_response: int = evidence.index(secret_url)
        baseline_offset: int = evidence.index("FULL CONFIGURATION BASELINE")
        self.assertLess(first_response, baseline_offset)
        self.assertIn("OVERALL VERDICT: PASS", evidence)

    def test_secret_bearing_http_url_rejection_only_records_value_in_evidence(self) -> None:
        secret_url: str = "https://secret-user:secret-password@example.com/record?token=secret-token"
        self.gateway.fields["http_url"] = secret_url
        before: dict[str, Any] = dict(self.gateway.fields)
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        console: str = "\n".join(self.lines)
        secret: str
        for secret in (secret_url, "secret-user", "secret-password", "secret-token"):
            self.assertNotIn(secret, console)
        self.assertIn("http_url has its public factory-default value", console)
        self.assertIn(secret_url, self.evidence())
        self.assertEqual(before, self.gateway.fields)
        self.assertFalse(self.ntp_capture.started)
        self.assertFalse(any("-sT" in call or "-sU" in call for call in self.nmap.calls))
        self.assertEqual(FACTORY_RESET_MESSAGE, result.recovery_message)

    def test_earlier_finding_survives_later_scan_error(self) -> None:
        self.nmap.tcp_open.add(23)
        self.nmap.fail_udp = True
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["TCP undocumented listeners"])
        self.assertIn("23/tcp", "\n".join(self.lines))
        self.assertIn('"result": "FAIL"', self.evidence())
        self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
        self.assertEqual("time.google.com", self.gateway.fields["ntp_server1"])

    def test_table_only_http_name_is_unverified(self) -> None:
        self.nmap.http_methods["192.0.2.10"] = "table"
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["documented HTTP listener"])
        self.assertEqual("PASS", result.outcomes["TCP coverage"])
        self.assertIn("method=table", "\n".join(self.lines))

    def test_http_name_without_method_is_unverified(self) -> None:
        self.nmap.http_methods["192.0.2.10"] = None
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["documented HTTP listener"])
        self.assertIn("method=missing", self.evidence())

    def test_probed_non_http_service_fails(self) -> None:
        self.nmap.http_service = "ssh"
        result: RunResult = self.execute()
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["documented HTTP listener"])

    def test_filtered_http_is_error_without_missing_listener_failure(self) -> None:
        self.nmap.http_filtered = True
        result: RunResult = self.execute()
        self.assertEqual(result.exit_code, 2)
        self.assertEqual(result.outcomes["documented HTTP listener"], "ERROR")
        self.assertEqual(result.outcomes["TCP coverage"], "ERROR")
        self.assertIn("1 filtered TCP port (80).", "\n".join(self.lines))
        self.assertNotIn('"result": "FAIL"', self.evidence())

    def assert_restored_after_reporting_error(self, result: RunResult, baseline: dict[str, Any]) -> None:
        self.assertEqual(result.exit_code, 2)
        self.assertEqual(result.outcomes["NTP configuration restoration"], "PASS")
        self.assertEqual(self.gateway.fields, baseline)
        self.assertEqual([(call.method, call.path, call.body) for call in self.wire_calls[-2:]], [
            ("POST", "/ruuvi.json", {"ntp_server1": baseline["ntp_server1"]}),
            ("GET", "/ruuvi.json", None),
        ])

    def test_failed_final_progress_still_restores_and_verifies_full_baseline(self) -> None:
        baseline: dict[str, Any] = dict(self.gateway.fields)
        original: Callable[[target.ProgressReporter, str], None] = cast(
            Callable[[target.ProgressReporter, str], None], target.ProgressReporter.step,
        )

        def step(reporter: target.ProgressReporter, message: str) -> None:
            if message.startswith("Restoring and verifying"):
                raise BrokenPipeError("terminal unavailable")
            original(reporter, message)

        with patch.object(target.ProgressReporter, "step", step):
            result: RunResult = self.execute()
        self.assert_restored_after_reporting_error(result, baseline)
        self.assertIn("OVERALL VERDICT: ERROR", self.evidence())

    def test_persistent_evidence_failure_after_mutation_does_not_block_recovery_http(self) -> None:
        baseline: dict[str, Any] = dict(self.gateway.fields)
        original: Callable[[target.EvidenceLog, str, Any], None] = cast(
            Callable[[target.EvidenceLog, str, Any], None], target.EvidenceLog.write,
        )
        failed: bool = False

        def write(log: target.EvidenceLog, label: str, value: Any = "") -> None:
            nonlocal failed
            failed = failed or self.gateway.fields["ntp_server1"] != baseline["ntp_server1"]
            if failed:
                raise OSError("evidence unavailable")
            original(log, label, value)

        with patch.object(target.EvidenceLog, "write", write):
            result: RunResult = self.execute()
        self.assert_restored_after_reporting_error(result, baseline)
        self.assertTrue(failed)

    def test_failed_evidence_creation_or_preamble_never_contacts_dut(self) -> None:
        operation: str
        for operation in ("create", "write"):
            with self.subTest(operation=operation), patch.object(
                target.EvidenceLog, operation, side_effect=OSError("secret path must not appear"),
            ):
                result: RunResult = self.execute()
            self.assertEqual(result.exit_code, 2)
            self.assertFalse(self.wire_calls)
            self.assertFalse(self.nmap.calls)
            self.assertNotIn("secret path", "\n".join(self.lines))

    def test_failed_finalization_returns_error_and_preserves_check_outcomes(self) -> None:
        with patch.object(target.EvidenceLog, "finish", side_effect=OSError("disk error")):
            result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual(result.outcomes["NTP configuration restoration"], "PASS")
        self.assertEqual("Overall verdict: ERROR", self.lines[-1])

    def test_failed_finalization_preserves_earlier_listener_failure(self) -> None:
        self.nmap.tcp_open.add(23)
        with patch.object(target.EvidenceLog, "finish", side_effect=OSError("disk error")):
            result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["TCP undocumented listeners"])
        self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
        self.assertIn("undocumented listener FAIL: 23/tcp", "\n".join(self.lines))
        self.assertEqual("Overall verdict: ERROR", self.lines[-1])

    def test_capture_failure_still_restores_applied_change(self) -> None:
        self.ntp_capture.fail_collect = True
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertTrue(self.ntp_capture.stopped)
        self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
        self.assertEqual("time.google.com", self.gateway.fields["ntp_server1"])
        self.assertFalse(any("-sU" in call and target.PORTS in call for call in self.nmap.calls))

    def test_capture_start_failure_never_changes_configuration(self) -> None:
        self.ntp_capture.fail_start = True
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("NOT RUN", result.outcomes["NTP configuration restoration"])
        self.assertEqual("time.google.com", self.gateway.fields["ntp_server1"])
        self.assertFalse(self.gateway.config_bodies)

    def test_lost_change_response_restores_possible_mutation(self) -> None:
        self.gateway.lose_change_response = True
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
        self.assertEqual("time.google.com", self.gateway.fields["ntp_server1"])

    def test_restoration_failure_reports_operator_recovery(self) -> None:
        self.gateway.fail_restore = True
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["NTP configuration restoration"])
        self.assertIn("Restore ntp_server1", result.recovery_message or "")
        self.assertIn("USER ACTION REQUIRED", self.evidence())
        self.assertIn("USER ACTION REQUIRED", "\n".join(self.lines))

    def test_change_side_effect_is_detected_and_unrestored_state_is_error(self) -> None:
        self.gateway.side_effect = True
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["NTP configuration restoration"])
        self.assertIn("full GET /ruuvi.json", result.recovery_message or "")

    def test_captured_port_must_match_sole_closed_filtered_port(self) -> None:
        self.ntp_capture.source_port = 62923
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["UDP coverage"])
        self.assertEqual("PASS", result.outcomes["NTP configuration restoration"])
        self.assertIn('"captured_sntp_source_port": 62923', self.evidence())
        self.assertIn("62923/udp is not listed as closed|filtered", "\n".join(self.lines))

    def test_timeout_incomplete_and_unstable_findings_are_errors(self) -> None:
        scenario: str
        for scenario in ("timeout", "incomplete", "unstable"):
            with self.subTest(scenario=scenario):
                self.setUp()
                if scenario == "timeout":
                    self.nmap.fail_udp = True
                elif scenario == "incomplete":
                    self.nmap.incomplete_udp = True
                else:
                    self.nmap.tcp_open.add(23)
                    self.nmap.unstable_tcp = True
                result: RunResult = self.execute()
                self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
                self.assertIn("EXCEPTION TYPE", self.evidence())


class TcpdumpCaptureTests(unittest.TestCase):
    """Exercise the real observer without spawning tcpdump or accessing host pipes."""

    def setUp(self) -> None:
        self.capture: target.TcpdumpNtpCapture = target.TcpdumpNtpCapture()
        self.process: MagicMock = MagicMock(spec=subprocess.Popen)
        self.process.stderr = MagicMock()
        self.process.stderr.fileno.return_value = 17
        self.process.returncode = 0
        self.process.poll.return_value = None
        self.process.communicate.return_value = (
            "IP 192.0.2.10.62922 > 192.0.2.20.123: NTPv4, Client", "1 packet captured\n",
        )

    def start(self, *, chunks: tuple[bytes, ...] = (b"tcpdump: listening on any\n",),
              ready: bool = True, times: tuple[float, ...] = (0.0, 1.0, 2.0)) -> tuple[str, ...]:
        spawn: MagicMock
        with patch.object(target.shutil, "which", return_value="/usr/bin/tcpdump"), \
                patch.object(target.subprocess, "Popen", return_value=self.process) as spawn, \
                patch.object(target.select, "select", return_value=([self.process.stderr] if ready else [], [], [])), \
                patch.object(target.os, "read", side_effect=chunks), \
                patch.object(target.time, "monotonic", side_effect=times):
            command: tuple[str, ...] = self.capture.start("192.0.2.10", "192.0.2.20")
            spawn.assert_called_once_with(list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            return command

    def test_split_readiness_and_successful_capture(self) -> None:
        command: tuple[str, ...] = self.start(chunks=(b"tcpdump: listen", b"ing on any\n"))
        self.assertEqual(("/usr/bin/tcpdump", "-i", "any", "-nn", "-l", "-c", "1", "-s", "0"), command[:-1])
        self.assertEqual(
            "src host 192.0.2.10 and dst host 192.0.2.20 and udp dst port 123 "
            "and udp[4:2] = 56 and (udp[8] & 7) = 3", command[-1],
        )
        result: target.NtpCaptureResult = self.capture.collect(25.0)
        self.assertEqual(62922, result.source_port)
        self.assertIn("listening on any", result.stderr)
        self.assertIn("1 packet captured", result.stderr)
        self.process.communicate.assert_called_once_with(timeout=25.0)
        self.process.poll.return_value = 0
        self.capture.stop()
        self.process.terminate.assert_not_called()
        self.process.kill.assert_not_called()
        self.assertIsNone(self.capture.process)

    def test_startup_early_exit_and_elapsed_deadline_cleanup(self) -> None:
        scenario: str
        for scenario in ("early_exit", "deadline"):
            with self.subTest(scenario=scenario):
                self.setUp()
                with self.assertRaises(target.ScanError):
                    self.start(chunks=(b"permission denied\n", b""),
                               times=(0.0, 11.0) if scenario == "deadline" else (0.0, 1.0, 2.0))
                self.process.terminate.assert_called_once_with()
                self.process.communicate.assert_called_once_with(timeout=3)
                self.assertIsNone(self.capture.process)

    def test_selector_timeout_raises_scan_error_without_another_clock_read(self) -> None:
        select_ready: MagicMock
        monotonic: MagicMock
        read: MagicMock
        with patch.object(target.shutil, "which", return_value="/usr/bin/tcpdump"), \
                patch.object(target.subprocess, "Popen", return_value=self.process), \
                patch.object(target.select, "select", return_value=([], [], [])) as select_ready, \
                patch.object(target.time, "monotonic", side_effect=(0.0, 1.0)) as monotonic, \
                patch.object(target.os, "read") as read:
            # An empty selector result consumes the remaining wait and must abort immediately.
            with self.assertRaisesRegex(target.ScanError, "did not become ready before the NTP configuration change"):
                self.capture.start("192.0.2.10", "192.0.2.20")
            select_ready.assert_called_once_with([self.process.stderr], [], [], 9.0)
            self.assertEqual(2, monotonic.call_count)
            read.assert_not_called()
        self.process.terminate.assert_called_once_with()
        self.process.communicate.assert_called_once_with(timeout=3)
        self.process.kill.assert_not_called()
        self.assertIsNone(self.capture.process)

    def test_missing_tool_and_missing_stderr(self) -> None:
        spawn: MagicMock
        with patch.object(target.shutil, "which", return_value=None), \
                patch.object(target.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(target.ScanError, "tcpdump is required"):
                self.capture.start("192.0.2.10", "192.0.2.20")
            spawn.assert_not_called()
        self.process.stderr = None
        with self.assertRaisesRegex(target.ScanError, "stderr is unavailable"):
            self.start()
        self.process.terminate.assert_called_once_with()
        self.assertIsNone(self.capture.process)

    def test_capture_timeout_then_kill_cleanup(self) -> None:
        self.start()
        self.process.communicate.side_effect = [
            subprocess.TimeoutExpired("tcpdump", 25), subprocess.TimeoutExpired("tcpdump", 3), ("", ""),
        ]
        with self.assertRaisesRegex(target.ScanError, "before timeout.*192.0.2.20 on UDP/123.*bridged Ethernet"):
            self.capture.collect(25)
        self.capture.stop()
        self.process.terminate.assert_called_once_with()
        self.process.kill.assert_called_once_with()
        self.assertEqual(3, self.process.communicate.call_count)
        self.assertIsNone(self.capture.process)
        self.capture.stop()
        self.assertEqual(3, self.process.communicate.call_count)

    def test_capture_rejects_bad_process_status_and_packet_output(self) -> None:
        scenario: str
        for scenario in ("status", "malformed", "wrong_dut", "wrong_host", "bad_port"):
            with self.subTest(scenario=scenario):
                self.setUp()
                self.start()
                output: str = "IP 192.0.2.10.62922 > 192.0.2.20.123: NTPv4, Client"
                if scenario == "status":
                    self.process.returncode = 1
                elif scenario == "malformed":
                    output = "no packets captured"
                elif scenario == "wrong_dut":
                    output = output.replace("192.0.2.10", "192.0.2.11")
                elif scenario == "wrong_host":
                    output = output.replace("192.0.2.20", "192.0.2.21")
                else:
                    output = output.replace("62922", "123")
                self.process.communicate.return_value = (output, "capture diagnostic")
                with self.assertRaises(target.ScanError):
                    self.capture.collect(25)
                self.capture.stop()
                self.process.terminate.assert_called_once_with()

    def test_collect_requires_started_capture(self) -> None:
        with self.assertRaisesRegex(target.ScanError, "not started"):
            self.capture.collect(25)


class WpsObservationTests(unittest.TestCase):
    station: str = "02:99:99:00:00:11"
    ap: str = "02:99:99:00:00:aa"

    def setUp(self) -> None:
        temp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory: Path = Path(temp.name)
        self.settings: Path = self.directory / "config.json"
        self.settings.write_text(json.dumps({"monitor": "mon0", "frequency_mhz": 2412, "reference_bssid": self.ap,
                                             "dut_info": "info.json", "positive_control": "active.pcapng"}))
        self.info: Path = self.directory / "info.json"
        self.info.write_text(json.dumps({"ESP_FW": "v1.17.7", "DEVICE_ID": CONFIG.gw_id, "DEVICE_ADDR": CONFIG.gw_mac,
                                        "WIFI_MAC": self.station, "ETHERNET_MAC": "02:99:99:00:00:12"}))
        (self.directory / "active.pcapng").write_bytes(b"control fixture")
        self.evidence: MagicMock = MagicMock(spec=target.EvidenceLog)
        self.evidence.path = self.directory / "run.log"
        self.control: str = self.frame(5, self.station, probe=True) + self.frame(6, self.ap)
        self.initialized: str = "".join(self.frame(t, self.ap) for t in range(100, 221, 2))
        self.repeated: str = "".join(self.frame(t, self.ap) for t in range(300, 421, 2))
        self.stats: str = "Packets received/dropped on interface 'mon0': 61/0 (pcap:0/dumpcap:0/flushed:0/ps_ifdrop:0)"
        self.repeat_stats: str = self.stats
        self.monitor: str = "type monitor\nchannel 1 (2412 MHz), width: 20 MHz"
        self.reports: list[str] = []
        self.monitor_checks: int = 0
        self.capture_count: int = 0
        self.dumpcap_exit: int = 0

    @staticmethod
    def frame(epoch: int, sender: str, *, probe: bool = False) -> str:
        return "\t".join([str(epoch), "2412", sender, "0x04" if probe else "", "0x01" if probe else "",
                          "0x0004" if probe else "", "0", "60", "60", ""]) + "\n"

    def tool(self, command: list[str], timeout: int, *, stdout: int = subprocess.PIPE) -> subprocess.CompletedProcess[str]:
        self.assertGreater(timeout, 0)
        if command[0] == "iw":
            self.monitor_checks += 1
            return subprocess.CompletedProcess(command, 0, self.monitor, "")
        if command[0] == "dumpcap":
            self.capture_count += 1
            self.assertIn("duration:120", command)
            capture_filter: str = command[command.index("-f") + 1]
            self.assertIn(f"subtype probe-req and wlan addr2 {self.station}", capture_filter)
            self.assertIn(f"subtype beacon and wlan addr2 {self.ap}", capture_filter)
            self.assertNotIn(CONFIG.gw_mac.lower(), capture_filter)
            self.assertEqual("-", command[command.index("-w") + 1])
            self.assertNotEqual(subprocess.PIPE, stdout)
            script: str = ("import sys\n"
                           "sys.stdout.buffer.write(bytes([255, 0, 128]))\n"
                           "sys.stderr.write(sys.argv[1])\n"
                           "sys.exit(int(sys.argv[2]))")
            stats: str = self.stats if self.capture_count == 1 else self.repeat_stats
            return run_tool([sys.executable, "-c", script, stats, str(self.dumpcap_exit)], timeout, stdout=stdout)
        self.assertEqual("tshark", command[0])
        body: str = self.initialized if self.capture_count == 1 else self.repeated
        if command[command.index("-r") + 1].endswith("active.pcapng"):
            body = self.control
        return subprocess.CompletedProcess(command, 0, body, "")

    def observe(self, end: float = 220.0) -> tuple[str, str]:
        self.capture_count = 0
        with patch.object(wps, "run_tool", self.tool), \
                patch.object(wps.time, "time", side_effect=[100.0, end, 300.0, 420.0]):
            return wps.observe_wps(self.settings, CONFIG, "v1.17.7", self.evidence, wps.time.monotonic() - 70,
                                   report=self.reports.append)

    def test_scoped_negative_and_positive_observations(self) -> None:
        self.assertEqual("PASS", self.observe()[0])
        self.assertEqual(1, self.capture_count)
        artifact: Path = next(self.directory.glob("run_wps_*.pcapng"))
        self.assertEqual(b"\xff\x00\x80", artifact.read_bytes())
        self.assertEqual(0o600, artifact.stat().st_mode & 0o777)
        self.initialized += self.frame(220, self.station, probe=True)
        self.assertEqual("FAIL", self.observe()[0])

    def test_dumpcap_failure_keeps_diagnostic_and_partial_artifact(self) -> None:
        self.dumpcap_exit = 1
        self.stats = "dumpcap: capture interface disappeared"
        verdict: str
        detail: str
        verdict, detail = self.observe()
        self.assertEqual("ERROR", verdict)
        self.assertIn("exit 1", detail)
        self.assertIn(self.stats, detail)
        label: str
        record: dict[str, Any]
        label, record = self.evidence.write.call_args.args
        self.assertEqual("WPS DUMPCAP ERROR", label)
        self.assertEqual(self.stats, record["stderr"])
        self.assertEqual(b"\xff\x00\x80", Path(record["artifact"]).read_bytes())

    def test_dumpcap_timeout_reports_its_last_diagnostic(self) -> None:
        timeout: subprocess.TimeoutExpired = subprocess.TimeoutExpired("dumpcap", 135, stderr=b"capture stalled")
        with patch(f"{__name__}.run_tool", side_effect=timeout):
            self.assertEqual(("ERROR", "dumpcap timeout after 135s: capture stalled"), self.observe())

    def test_missing_drops_and_ambiguous_probes_are_not_retried(self) -> None:
        self.stats = ""
        self.assertEqual(("ERROR", "dumpcap did not report a drop count"), self.observe())
        self.stats = "Packets received/dropped on interface 'mon0': 61/3"
        self.initialized += self.frame(220, self.station, probe=True).replace("0x0004", "0x0000")
        expected: str = "ambiguous DUT probe or invalid radio frame metadata, dumpcap reported 3 dropped packets"
        self.assertEqual(("ERROR", expected), self.observe())
        self.assertEqual([], self.reports)
        self.assertEqual(1, self.capture_count)

    def test_gap_repeats_one_independent_window_and_keeps_both_artifacts(self) -> None:
        self.initialized = self.initialized.replace(self.frame(146, self.ap), "")
        self.assertEqual("PASS", self.observe()[0])
        self.assertEqual((2, 4), (self.capture_count, self.monitor_checks))
        self.assertEqual(1, len(self.reports))
        self.assertIn("reference beacon gap of 4.000000 s at +44.000 s exceeded 3 s", self.reports[0])
        records: list[dict[str, Any]] = [call.args[1] for call in self.evidence.write.call_args_list
                                         if call.args[0] == "WPS INITIALIZED OBSERVATION"]
        self.assertEqual([(1, 100, 220, 4), (2, 300, 420, 2)],
                         [(r["attempt"], r["start_epoch_utc"], r["end_epoch_utc"], r["max_beacon_gap_s"])
                          for r in records])
        artifacts: set[Path] = {Path(r["artifact"]) for r in records}
        self.assertEqual(2, len(artifacts))
        self.assertEqual(artifacts, set(self.directory.glob("run_wps_*.pcapng")))

    def test_persistent_drops_do_not_pass_or_trigger_a_third_capture(self) -> None:
        self.stats = "Packets received/dropped on interface 'mon0': 61/3"
        self.repeat_stats = "Packets received/dropped on interface 'mon0': 61/2"
        self.assertEqual(("ERROR", "dumpcap reported 2 dropped packets"), self.observe())
        self.assertEqual(2, self.capture_count)
        self.assertEqual(1, len(self.reports))
        self.assertIn("dumpcap reported 3 dropped packets", self.reports[0])

    def test_complementary_boundary_gaps_cannot_be_combined_to_pass(self) -> None:
        self.initialized = "".join(self.frame(t, self.ap) for t in range(104, 221, 2))
        self.repeated = "".join(self.frame(t, self.ap) for t in range(300, 417, 2))
        verdict: str
        detail: str
        verdict, detail = self.observe()
        self.assertEqual("ERROR", verdict)
        self.assertIn("gap of 4.000000 s at +0.000 s", self.reports[0])
        self.assertIn("gap of 4.000000 s at +116.000 s", detail)

    def test_probe_on_either_attempt_fails_even_with_loss(self) -> None:
        self.initialized = ""
        self.repeated += self.frame(420, self.station, probe=True)
        self.assertEqual("FAIL", self.observe()[0])
        self.assertEqual(2, self.capture_count)
        self.assertIn("no reference beacons", self.reports[0])
        self.initialized = self.frame(102, self.station, probe=True)
        self.stats = "Packets received/dropped on interface 'mon0': 1/3"
        self.assertEqual("FAIL", self.observe()[0])
        self.assertEqual(1, self.capture_count)

    def test_short_or_invalid_timing_does_not_trigger_a_retry(self) -> None:
        self.initialized = self.frame(102, self.ap)
        self.assertIn("short capture", self.observe(end=211.0)[1])
        self.initialized += self.frame(101, self.ap)
        self.assertIn("out-of-order", self.observe()[1])
        self.initialized = self.frame(102, self.ap).replace("102\t", "nan\t")
        self.assertIn("invalid radio frame metadata", self.observe()[1])
        self.assertEqual([], self.reports)

    def test_no_capture_for_wrong_control_identity_or_channel(self) -> None:
        before: str = self.control
        self.control = self.control.replace(self.station, self.ap)
        with self.assertRaisesRegex(ValueError, "positive control"):
            self.observe()
        self.control = before
        self.monitor = self.monitor.replace("2412", "2437")
        with self.assertRaisesRegex(ValueError, "monitor interface"):
            self.observe()
        self.info.write_text(self.info.read_text().replace(CONFIG.gw_mac, "00:11:22:33:44:55"))
        with self.assertRaisesRegex(ValueError, "verified DUT"):
            self.observe()
        self.assertEqual(0, self.capture_count)

    def test_wrong_firmware_and_ethernet_station_mixup_reject_capture(self) -> None:
        original: str = self.info.read_text()
        self.info.write_text(original.replace("v1.17.7", "v1.17.6"))
        with self.assertRaisesRegex(ValueError, "firmware"):
            self.observe()
        self.info.write_text(original.replace(self.station, "02:99:99:00:00:12"))
        with self.assertRaisesRegex(ValueError, "distinct"):
            self.observe()
        self.assertEqual(0, self.capture_count)


ROUTER: str = "02:00:00:00:00:ab"
STATION: str = "02:00:00:00:00:01"
SETUP_AP: str = "02:00:00:00:00:02"
INFO: dict[str, str] = {"DEVICE_ADDR": CONFIG.gw_mac, "DEVICE_ID": CONFIG.gw_id, "ESP_FW": "test-fw",
                        "WIFI_MAC": STATION, "ETHERNET_MAC": "02:00:00:00:00:03"}


class BenchGateway(ScanGateway):
    def __init__(self) -> None:
        super().__init__()
        self.fields.update({"wifi_sta_config": {"ssid": ""}, "use_eth": True, "eth_dhcp": True, "fw_ver": "test-fw"})
        self.wifi: bool = False
        self.wps_active: bool = False
        self.hotspot_open: bool = False
        self.wrong_identity: bool = False
        self.wrong_recovery: bool = False
        self.unreachable_recovery_reads: int = 0
        self.expire_on_recovery: bool = False
        self.refresh_timeout: bool = False
        self.enrolled: bool = False
        self.corrupt_recovery: bool = False
        self.corrupt_save: bool = False
        self.empty_saves: int = 0
        self.lost: str = ""
        self.hotspot_calls: list[tuple[str, str]] = []
        self.payload: dict[str, str] | None = None
        self.shared_key: bytes = b""

    def status(self) -> FakeResponse:
        return FakeResponse(200, {"ssid": "Test:AP" if self.wifi else None, "urc": 0,
                                  "ip": "192.0.2.12" if self.wifi else "192.0.2.10"})

    def setup_response(self, request: requests.PreparedRequest) -> FakeResponse:
        path: str = urlsplit(request.url or "").path
        method: str = request.method or ""
        body: dict[str, Any] = json.loads(request.body) if request.body else {}
        self.hotspot_calls.append((method, path))
        if method == "GET":
            if path == "/auth":
                raw: bytes = base64.b64decode(request.headers[HttpHeader.RUUVI_ECDH_PUBLIC_KEY])
                point: ECC.EccPoint = ECC.EccPoint(int.from_bytes(raw[1:33], "big"), int.from_bytes(raw[33:], "big"))
                shared: ECC.EccPoint = point * int(self.server_key.d)
                self.shared_key = hashlib.sha256(int(shared.x).to_bytes(32, "big")).digest()
                return FakeResponse(200, {}, {HttpHeader.RUUVI_ECDH_PUBLIC_KEY: self.server_public_b64})
            if path == "/info.json":
                if self.wps_active and self.unreachable_recovery_reads:
                    self.unreachable_recovery_reads -= 1
                    if self.expire_on_recovery:
                        self.hotspot_open = False
                    raise requests.ConnectionError("[Errno 113] No route to host")
                wrong: bool = self.wrong_identity or (self.wps_active and self.wrong_recovery)
                return FakeResponse(200, {**INFO, "DEVICE_ID": "other" if wrong else CONFIG.gw_id})
            if path == "/ruuvi.json":
                if self.wps_active and self.refresh_timeout:
                    raise requests.Timeout("No reply during WPS startup")
                return self._config_response()
            if path == "/status.json":
                return self.status()
        if method == "DELETE" and path == "/connect.json":
            self.wps_active = False
            return FakeResponse(200, {})
        if method != "POST":
            raise AssertionError((method, path))
        if path == "/connect_wps":
            self.wps_active = True
            if self.enrolled:
                self.wifi = True
                self.fields.update({"use_eth": False, "wifi_sta_config": {"ssid": "unexpected"}})
        elif path == "/ruuvi.json" and body == {"use_eth": True, "eth_dhcp": True}:
            self.fields.update(body)
        elif path == "/ruuvi.json" and request.body == b"{}":
            self.empty_saves += 1
            self.hotspot_open = False
            self._apply_config({})
            if self.corrupt_save:
                self.fields["coordinates"] = "unexpected"
        elif path == "/connect.json" and body == {"ssid": None, "password": None}:
            self.wifi = False
            if self.corrupt_recovery:
                self.fields["use_mqtt"] = True
        elif path == "/connect.json":
            if request.headers.get(HttpHeader.RUUVI_ECDH_ENCRYPTED) == "true":
                cipher: CbcMode = AES.new(self.shared_key, AES.MODE_CBC, base64.b64decode(body["iv"]))
                self.payload = json.loads(unpad(cipher.decrypt(base64.b64decode(body["encrypted"])), 16))
                if self.payload != {"ssid": "Test:AP", "password": "test_SECRET"}:
                    raise AssertionError("Incorrect station provisioning")
            elif body != {"ssid": "Test:AP", "password": None} or self.fields["wifi_sta_config"]["ssid"] != "Test:AP":
                raise AssertionError("Incorrect saved-profile selection")
            self.fields.update({"use_eth": False, "wifi_sta_config": {"ssid": "Test:AP"}})
            self.wifi = True
        else:
            raise AssertionError((method, path))
        if self.lost == path and (path != "/connect.json" or self.wifi):
            self.lost = ""
            raise requests.Timeout("reply lost")
        return FakeResponse(200, {})


class BenchSession(FakeSession):
    def __init__(self, gateway: BenchGateway) -> None:
        super().__init__(gateway)
        self.bench: BenchGateway = gateway

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> FakeResponse:
        url: str = request.url or ""
        if urlsplit(url).hostname == wps.HOTSPOT_IP:
            if (not isinstance(self.get_adapter(url), target.SetupAdapter) or self.trust_env
                    or kwargs.get("allow_redirects") is not False):
                raise AssertionError("Setup request is not bound to the dedicated adapter")
            return self.bench.setup_response(request)
        if urlsplit(url).path == "/status.json" and self.authorized:
            return self.bench.status()
        return super().send(request, **kwargs)


class PassiveScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.evidence: MagicMock = MagicMock(spec=target.EvidenceLog)
        self.process: MagicMock = MagicMock()
        self.process.poll.return_value = None
        self.process.returncode = -15
        self.radio: wps.BenchRadio = wps.BenchRadio(CONFIG, Path("."), self.evidence, MagicMock())
        self.radio.interface = "test0"
        self.radio.scan_frequencies = (2412, 2422)
        self.start: bytes = b"1797139768.396924: test0 (phy #1): scan started\n"
        self.finish: bytes = b"1797139771.013024: test0 (phy #1): scan finished: 2412 2422, private_ssid\n"
        self.tools: MagicMock = MagicMock()
        self.tools.side_effect = [subprocess.CompletedProcess([], 0, "", ""),
                                  subprocess.CompletedProcess([], 0, "", ""),
                                  subprocess.CompletedProcess([], 0, f"BSS {ROUTER}(on test0)\n\tfreq: 2422\n", "")]

    def scan(self, chunks: list[bytes]) -> list[wps.AccessPoint]:
        listener: MagicMock
        with patch.object(wps.subprocess, "Popen", return_value=self.process) as listener, \
                patch.object(wps, "run_tool", self.tools), patch.object(wps.time, "time", return_value=1797139768.0), \
                patch.object(wps.select, "select", return_value=([self.process.stdout], [], [])), \
                patch.object(wps.os, "read", side_effect=chunks):
            result: list[wps.AccessPoint] = self.radio.scan()
        self.assertEqual(["stdbuf", "-oL", "iw", "event", "-t"], listener.call_args.args[0])
        return result

    def test_fresh_pair_from_same_station_allows_one_dump(self) -> None:
        old: bytes = b"1797139758.554460: test0 (phy #1): scan aborted:\n"
        other: bytes = self.finish.replace(b"test0", b"other0")
        result: list[wps.AccessPoint] = self.scan([old + self.start[:18], self.start[18:] + other + self.finish])
        self.assertEqual([wps.AccessPoint(ROUTER, 2422, "")], result)
        self.assertEqual([["ip", "link", "set", "dev", "test0", "up"],
                          ["iw", "dev", "test0", "scan", "trigger", "freq", "2412", "2422", "flush", "passive"],
                          ["iw", "dev", "test0", "scan", "dump"]],
                         [call.args[0] for call in self.tools.call_args_list])
        self.assertNotIn("private_ssid", str(self.evidence.write.call_args_list))
        self.process.stdout.close.assert_called_once()
        self.process.terminate.assert_called_once()
        self.process.wait.assert_called_once_with(timeout=2)

    def test_no_dump_for_aborted_stale_incomplete_or_conflicting_events(self) -> None:
        record: bytes
        for record in (self.start + self.finish.replace(b"finished", b"aborted"),
                       self.start + self.finish.replace(b"#1", b"#2"),
                       self.start + self.start + self.finish,
                       self.start + self.finish.rstrip(b"\n"),
                       self.start + self.finish.replace(b"test0", b"other0"),
                       self.start.replace(b"1797139768", b"1797139758") + self.finish):
            with self.subTest(record=record):
                self.tools.reset_mock()
                self.tools.side_effect = None
                self.tools.return_value = subprocess.CompletedProcess([], 0, "", "")
                with self.assertRaises(subprocess.SubprocessError):
                    self.scan([record, b""])
                self.assertEqual(2, self.tools.call_count)
                self.assertTrue(self.process.terminate.called)

    def test_listener_timeout_kills_unresponsive_child_and_does_not_dump(self) -> None:
        self.process.wait.side_effect = [subprocess.TimeoutExpired("iw", 2), -9]
        with patch.object(wps.subprocess, "Popen", return_value=self.process), \
                patch.object(wps, "run_tool", self.tools), \
                patch.object(wps.select, "select", side_effect=[([self.process.stdout], [], []), ([], [], [])]), \
                patch.object(wps.time, "time", return_value=1797139768.0), \
                patch.object(wps.os, "read", return_value=self.start), \
                self.assertRaisesRegex(subprocess.TimeoutExpired, "completion"):
            self.radio.scan()
        self.assertEqual(2, self.tools.call_count)
        self.process.kill.assert_called_once()
        self.assertEqual(2, self.process.wait.call_count)


class BenchWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        temp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root: Path = Path(temp.name)
        self.env: str = (f"gw_id={CONFIG.gw_id}\ngw_mac={CONFIG.gw_mac}\ngw_hostname=192.0.2.10\n"
                         "wifi_ssid=Test:AP\nwifi_password=test_SECRET\n")
        self.lines: list[str] = []
        self.gateway: BenchGateway = BenchGateway()
        self.wifi_mdns: FakeMdnsSocket = FakeMdnsSocket()
        self.nmap: FakeNmap = FakeNmap()
        self.nmap.udp_ambiguous[62922] = "closed|filtered"
        self.commands: list[str] = []
        self.missing: set[str] = set()
        self.temp_flags: int = 0
        self.networking: str = "enabled"
        self.radio_state: str = "enabled"
        self.route: str = "192.0.2.10 dev eth0 src 192.0.2.20 uid 0\n    cache\n"
        self.mode: str = "managed"
        self.modes: str = "Supported interface modes:\n\t * monitor\n"
        self.stations: str = "test0:wifi:disconnected\neth0:ethernet:connected\nwlan0:wifi:connected"
        self.phy_bands: str = ("\t\t* 2412 MHz [1] (20.0 dBm)\n\t\t* 2422 MHz [3] (20.0 dBm)\n"
                               "\t\t* 2467 MHz [12] (20.0 dBm) (no IR)\n\t\t* 2484 MHz [14] (disabled)\n"
                               "\t\t* 5200 MHz [40] (20.0 dBm)\n")
        self.aps: str = f"2422 MHz:{ROUTER}:95:Test:AP\n5200 MHz:02:00:00:00:00:bc:85:Test:AP"
        self.states: list[str] = ["idle"]
        self.terminal: MagicMock = MagicMock()
        self.terminal.isatty.return_value = True
        self.terminal.readline.return_value = "\n"
        self.sleeps: list[float] = []
        self.scan_results: str | None = None
        self.read_timeouts: int = 0
        self.link_down: bool = False
        self.wait_for_scan: MagicMock = MagicMock()
        self.closure_scans: list[str | None] = []
        self.recovery_scans: list[str | None] = []
        self.recovery_connect_results: list[str] = []
        self.recovery_links: list[str] = []
        self.one_scan_per_link: bool = False
        self.scanned_since_down: bool = False
        self.lingering_hotspot: int = 0
        self.discovery_timeouts: int = 0
        self.tune: int = 2422
        self.wrong_channel: int = 0
        self.lease: str = "10.10.0.2"
        self.errors: list[str] = []
        self.hotspot: str = f"BSS {SETUP_AP}(on test0)\n\tfreq: 2412\n\tSSID: Configure Ruuvi Gateway EEFF\n"
        self.reopen: int = 0
        self.controls: tuple[int, list[float], bool] = (2, [1.0, 2.0], False)
        self.control_checks: MagicMock = MagicMock()
        self.observations: list[tuple[str, str]] = [("PASS", "observed"), ("PASS", "observed")]
        self.stop_capture: bool = False
        self.no_dhcp: bool = False
        self.reference_mhz: int = 2422

    def tool(self, args: list[str], timeout: int, *, stdout: int = subprocess.PIPE) -> subprocess.CompletedProcess[str]:
        self.assertGreater(timeout, 0)
        cmd: str = " ".join(args)
        self.commands.append(cmd)
        result: str = ""
        if self.errors and self.errors[0] in cmd:
            self.errors.pop(0)
            raise subprocess.CalledProcessError(1, args, stderr="temporary failure")
        if cmd == "busybox --list":
            result = "sh" if self.no_dhcp else "sh\nudhcpc\n"
        elif cmd == "nmcli networking":
            result = self.networking + "\n"
        elif cmd == "nmcli radio wifi":
            result = self.radio_state + "\n"
        elif cmd == "ip -4 route get 192.0.2.10":
            result = self.route
        elif "DEVICE,TYPE,STATE" in cmd:
            result = self.stations
        elif "FREQ,BSSID,SIGNAL,SSID" in cmd:
            result = self.aps
        elif cmd.startswith("iw phy "):
            result = self.modes + self.phy_bands
        elif cmd.startswith("iw dev wpsmon0 set freq "):
            self.tune = int(args[-1])
        elif cmd == "iw dev wpsmon0 info":
            mhz: int = self.tune
            if self.wrong_channel:
                self.wrong_channel -= 1
                mhz = 2437
            result = f"type monitor\nchannel 3 ({mhz} MHz), width: 20 MHz\n"
        elif cmd.endswith(" info"):
            result = f"wiphy 1\ntype {self.mode}\n"
        elif "GENERAL.STATE" in cmd:
            result = "30 (disconnected)"
        elif "GENERAL.AUTOCONNECT" in cmd:
            result = "yes"
        elif cmd.startswith("dumpcap "):
            if self.stop_capture and "probe-req" in cmd:
                raise KeyboardInterrupt
            os.write(stdout, b"simulated radiotap")
        elif cmd.startswith("tshark "):
            state: str = self.states.pop(0)
            result = {"pbc": "1|1|0x0004\n", "idle": "1||\n2||\n3||\n", "unknown": ""}[state]
        elif cmd == "ip link set dev test0 down":
            self.scanned_since_down = False
        elif cmd == "iw dev test0 scan dump":
            if self.read_timeouts:
                self.read_timeouts -= 1
                raise subprocess.TimeoutExpired(args, timeout)
            if self.scan_results is None:
                raise AssertionError("No pending scan results")
            result = self.scan_results
            self.scan_results = None
        elif cmd.startswith("iw dev test0 scan trigger ") and cmd.endswith("flush passive"):
            self.scan_results = None
            if self.link_down:
                self.link_down = False
                raise subprocess.CalledProcessError(156, args, stderr="command failed: Network is down (-100)")
            if self.one_scan_per_link and self.scanned_since_down:
                raise subprocess.TimeoutExpired(args, timeout)
            self.scanned_since_down = True
            samples: list[str | None] = self.recovery_scans if self.gateway.wps_active else self.closure_scans
            if samples and (self.gateway.wps_active or not self.gateway.hotspot_open):
                sample: str | None = samples.pop(0)
                if sample is None:
                    raise subprocess.TimeoutExpired(args, timeout)
                self.scan_results = sample
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            if "freq" not in args or str(self.reference_mhz) in args:
                result = f"BSS {ROUTER}(on test0)\n\tfreq: {self.reference_mhz}\n\tSSID: Test:AP\n"
            if self.gateway.hotspot_open and self.discovery_timeouts:
                self.discovery_timeouts -= 1
                raise subprocess.TimeoutExpired(args, timeout)
            if self.gateway.wps_active and self.reopen:
                self.reopen -= 1
            elif self.gateway.hotspot_open:
                setup_mhz: str = "2422" if self.gateway.wifi else "2412"
                if "freq" not in args or setup_mhz in args:
                    result += self.hotspot.replace("2412", setup_mhz)
            elif self.gateway.empty_saves and self.lingering_hotspot:
                result += self.hotspot
                self.lingering_hotspot -= 1
            self.scan_results = result
            result = ""
        elif "connect -w" in cmd and self.gateway.wps_active and self.recovery_connect_results:
            result = self.recovery_connect_results.pop(0)
        elif cmd.endswith(" link"):
            freq: int = 2422 if self.gateway.wifi else 2412
            result = f"Connected to {SETUP_AP} (on test0)\n\tSSID: Configure Ruuvi Gateway EEFF\n\tfreq: {freq}\n"
            if self.gateway.wps_active and self.recovery_links:
                result = self.recovery_links.pop(0)
        elif cmd.startswith("busybox udhcpc"):
            result = f"LEASE={self.lease}\n"
        return subprocess.CompletedProcess(args, 0, stdout=result, stderr="")

    def execute(self, *, timed_scans: bool = False) -> RunResult:
        def resolver(host: str, _port: int | None, **_kwargs: Any) -> ResolveRecords:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 0))]

        def operator(message: str) -> None:
            self.lines.append(message)
            if "PRESS CONFIGURE" in message:
                self.gateway.hotspot_open = True

        (self.root / ".env").write_text(self.env, encoding="utf-8")
        self.control_checks.return_value = self.controls
        with patch.object(wps, "run_tool", side_effect=self.tool), \
                patch.object(wps, "scan_events"), patch.object(wps, "wait_for_scan", self.wait_for_scan), \
                patch.object(wps.shutil, "which", side_effect=lambda name: None if name in self.missing else name), \
                patch.object(wps, "MONITOR_PATH", self.root / "wpsmon0"), \
                patch.object(wps.os, "statvfs", return_value=MagicMock(f_flag=self.temp_flags)), \
                patch.object(wps.socket, "socket"), patch.object(wps.time, "sleep", side_effect=self.sleeps.append), \
                patch.object(sys, "stdin", self.terminal), \
                patch.object(wps, "inspect_frames", self.control_checks), \
                patch.object(wps, "observe_wps", side_effect=self.observations):
            return target.execute_test_5_6_1_2_c(
                self.root, session_factory=lambda: BenchSession(self.gateway),
                runner=None if timed_scans else self.nmap, resolver=resolver,
                socket_factory=lambda family, kind: self.wifi_mdns if self.gateway.wifi else FakeMdnsSocket(),
                find_executable=lambda name: "/fake/nmap",
                local_ip=lambda dut_ip: "192.0.2.20", capture_factory=lambda: FakeNtpCapture(self.gateway),
                privilege=lambda: True, clock=lambda: 1.0, now=lambda: NOW, output=operator,
            )

    def test_live_eta_is_per_scan_phase_and_mirrored_without_extra_steps(self) -> None:
        timeouts: list[int] = []

        def simulate(command: list[str], *, report: Callable[[ScanProgress | None, int], None],
                     timeout: int, clock: Callable[[], float]) -> subprocess.CompletedProcess[str]:
            self.assertEqual(1.0, clock())
            self.assertEqual("30s", command[command.index("--stats-every") + 1])
            timeouts.append(timeout)
            report(None, 45)
            report(ScanProgress("UDP Scan" if "-sU" in command else "Connect Scan", 30.2, 1800000000, 140), 60)
            report(ScanProgress("Service scan", 0, 1800000140, None), 200)
            return self.nmap(command, timeout=timeout)

        with patch.object(target.subprocess, "run", side_effect=self.nmap), \
                patch("test_5_6_1_2_c.run_nmap_with_progress", side_effect=simulate):
            result: RunResult = self.execute(timed_scans=True)
        self.assertEqual("PASS", result.verdict, self.lines)
        self.assertEqual([630, 1830, 2730, 3630], timeouts)
        self.assertEqual(28, sum(line.startswith("[Step ") for line in self.lines))
        log: str = next((self.root / "logs").glob("*.log")).read_text(encoding="utf-8")
        finish: datetime = datetime.fromtimestamp(1800000140, tz=timezone.utc).astimezone()
        label: str
        for label in ("Ethernet TCP", "Ethernet UDP", "Wi-Fi TCP", "Wi-Fi UDP"):
            expected: str = (f"{label} port scan 30.2% | elapsed 00:01:00 | ~00:02:20 left | "
                             f"ETA {finish:%H:%M:%S} local")
            self.assertIn(expected, self.lines)
            self.assertIn(expected, log)
            self.assertIn(f"{label} scan in progress | elapsed 00:00:45 | waiting for Nmap ETA", self.lines)
            self.assertIn(f"{label} service detection 0.0% | elapsed 00:03:20 | ETA pending", self.lines)

    def test_default_run_discovers_wifi_provisions_and_scans_both_transports(self) -> None:
        result: RunResult = self.execute()
        self.assertEqual("PASS", result.verdict, self.lines)
        self.assertEqual({"PASS"}, set(result.outcomes.values()))
        self.assertEqual(["192.0.2.10"] * 2 + ["192.0.2.12"] * 2,
                         [cmd[-1] for cmd in self.nmap.calls if "-p" in cmd])
        self.assertEqual(28, sum(line.startswith("[Step ") for line in self.lines))
        self.assertTrue(self.gateway.fields["use_eth"])
        self.assertEqual("time.google.com", self.gateway.fields["ntp_server1"])
        self.assertEqual("Test:AP", self.gateway.fields["wifi_sta_config"]["ssid"])
        self.assertEqual(3, self.terminal.readline.call_count)
        self.assertFalse(any(line.startswith("Select ") for line in self.lines))
        output: str = "\n".join(self.lines)
        self.assertNotIn("PRESS THE ROUTER", output)
        self.assertNotIn("both buttons", output.lower())
        self.assertNotIn("Leave the router alone", output)
        self.assertEqual(1, output.count("Do not activate WPS on the router"))
        self.assertIn("Starting WPS on the gateway automatically", output)
        self.assertEqual(3, output.count("Closing the gateway setup hotspot automatically"))
        self.assertEqual(2, output.count("Wait for the next CONFIGURE prompt"))
        self.assertEqual(3, self.gateway.empty_saves)
        self.assertNotIn(65, self.sleeps)
        self.assertEqual(3, sum("PRESS CONFIGURE" in line for line in self.lines))
        self.assertEqual([("POST", "/connect_wps"), ("DELETE", "/connect.json"), ("POST", "/connect.json"),
                          ("POST", "/ruuvi.json"), ("POST", "/connect.json"), ("POST", "/ruuvi.json"),
                          ("DELETE", "/connect.json"), ("POST", "/ruuvi.json"), ("POST", "/connect.json"),
                          ("POST", "/ruuvi.json")],
                         [call for call in self.gateway.hotspot_calls if call[0] != "GET"])
        scans: set[str] = {cmd for cmd in self.commands if cmd.startswith("iw dev test0 scan ")}
        self.assertEqual({"iw dev test0 scan trigger freq 2412 2422 2467 flush passive",
                          "iw dev test0 scan trigger freq 2412 flush passive",
                          "iw dev test0 scan trigger freq 2422 flush passive", "iw dev test0 scan dump"}, scans)
        self.assertIn(f"iw dev test0 connect -w Configure Ruuvi Gateway EEFF 2412 {SETUP_AP}", self.commands)
        self.assertIn(f"iw dev test0 connect -w Configure Ruuvi Gateway EEFF 2422 {SETUP_AP}", self.commands)
        self.assertTrue(list((self.root / "logs").glob("wps-control-*/wps.json")))
        self.assertNotIn("test_SECRET", next((self.root / "logs").glob("*.log")).read_text(encoding="utf-8"))
        self.assertNotIn("test_SECRET", str(self.commands + self.lines))
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_nonroot_prints_invocation_before_test(self) -> None:
        output: MagicMock
        with patch.object(os, "geteuid", return_value=1000), patch("builtins.print") as output:
            self.assertEqual(2, target.main())
        self.assertIn("sudo .venv/bin/python test_5_6_1_2_c.py", str(output.call_args))

    def test_non_linux_prints_guest_requirements(self) -> None:
        output: MagicMock
        with patch.object(sys, "platform", "darwin"), patch("builtins.print") as output:
            self.assertEqual(2, target.main())
        self.assertIn("bridged Ethernet and USB Wi-Fi passthrough", str(output.call_args))

    def assert_host_error(self, hint: str) -> None:
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual(("NOT RUN", "NOT RUN"), (result.outcomes["LAN"], result.outcomes["WPS"]))
        self.assertFalse(self.gateway.calls)
        self.assertFalse(self.gateway.hotspot_calls)
        self.terminal.readline.assert_not_called()
        self.assertFalse(any("managed no" in cmd or "link set" in cmd or "apt " in cmd for cmd in self.commands))
        self.assertFalse(any("-p" in cmd for cmd in self.nmap.calls))
        output: str = "\n".join(self.lines)
        self.assertIn(hint, output)
        self.assertNotIn("test_SECRET", output)
        self.assertNotIn("PRESS CONFIGURE", output)
        log: str = next((self.root / "logs").glob("*.log")).read_text(encoding="utf-8")
        self.assertIn(hint, log)

    def test_all_missing_tools_print_one_ubuntu_install_command(self) -> None:
        self.missing = {"busybox", "nmcli", "ip", "iw", "nmap", "tcpdump", "tshark", "dumpcap", "stdbuf",
                        "/usr/bin/python3"}
        self.assert_host_error("sudo apt install busybox-static coreutils iproute2 iw network-manager nmap "
                               "python3-minimal tcpdump tshark wireshark-common")
        output: str = "\n".join(self.lines)
        self.assertEqual(1, output.count("sudo apt install"))
        self.assertIn("sudo apt update", output)
        tool: str
        for tool in self.missing:
            self.assertIn(tool, output.split("On Ubuntu")[0])
        self.assertFalse(self.commands)
        self.assertFalse(self.nmap.calls)

    def test_incomplete_busybox_and_missing_tool_reported_together(self) -> None:
        self.no_dhcp = True
        self.missing = {"dumpcap"}
        self.assert_host_error("sudo apt install busybox-static wireshark-common")
        self.assertIn("udhcpc", "\n".join(self.lines))

    def test_broken_busybox_reports_install_command(self) -> None:
        self.errors = ["busybox --list"]
        self.assert_host_error("sudo apt install busybox-static")

    def test_dhcp_hook_requires_executable_temp_directory(self) -> None:
        self.temp_flags = os.ST_NOEXEC
        self.assert_host_error("Set TMPDIR for the sudo invocation")

    def test_reserved_monitor_must_be_free(self) -> None:
        (self.root / "wpsmon0").mkdir()
        self.assert_host_error("wpsmon0 already exists. Check iw dev")

    def test_old_nmap_reports_upgrade_before_gateway_access(self) -> None:
        self.nmap.version = "Nmap version 7.39"
        self.assert_host_error("sudo apt install nmap")
        self.assertIn("older than required 7.40", "\n".join(self.lines))

    def test_network_manager_unreachable(self) -> None:
        self.errors = ["nmcli networking"]
        self.assert_host_error("sudo systemctl start NetworkManager")

    def test_networking_disabled(self) -> None:
        self.networking = "disabled"
        self.assert_host_error("sudo nmcli networking on")

    def test_radio_disabled(self) -> None:
        self.radio_state = "disabled"
        self.assert_host_error("sudo nmcli radio wifi on")

    def test_dut_route_missing(self) -> None:
        self.errors = ["ip -4 route get"]
        self.assert_host_error("bridge the guest adapter to wired Ethernet")

    def test_dut_route_uses_wifi(self) -> None:
        self.route = "192.0.2.10 dev wlan0 src 192.0.2.20"
        self.assert_host_error("Expected a wired IPv4 route")

    def test_ethernet_route_has_no_carrier(self) -> None:
        self.route = "192.0.2.10 dev eth0 src 192.0.2.20 linkdown"
        self.assert_host_error("Connect Ethernet to the lab LAN")

    def test_gateway_route_warns_without_assuming_nat(self) -> None:
        self.route = "192.0.2.10 via 192.0.2.1 dev eth0 src 192.0.2.20"
        self.assertEqual(0, self.execute().exit_code, self.lines)
        self.assertIn("send NTP to 192.0.2.20 on UDP/123", "\n".join(self.lines))

    def test_unmanaged_adapter(self) -> None:
        self.stations = "test0:wifi:unmanaged"
        self.assert_host_error("sudo nmcli device set test0 managed yes")

    def test_no_usb_wifi_adapter(self) -> None:
        self.stations = "eth0:ethernet:connected"
        self.assert_host_error("USB passthrough")

    def test_wrong_station_mode(self) -> None:
        self.mode = "monitor"
        self.assert_host_error("return test0 to managed station mode")

    def test_no_monitor_support(self) -> None:
        self.modes = "Supported interface modes:\n\t * managed\n"
        self.assert_host_error("test0 lacks monitor mode")

    def test_failed_driver_query(self) -> None:
        self.errors = ["iw dev test0 info"]
        self.assert_host_error("Check its Linux driver and firmware")

    def test_required_setup_fails_before_radio_activity(self) -> None:
        self.env = self.env.split("wifi_ssid=")[0]
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("wifi_password", "\n".join(self.lines))
        self.assertFalse(self.commands)

    def test_unrelated_saved_network_is_preserved(self) -> None:
        self.gateway.fields["wifi_sta_config"] = {"ssid": "other"}
        self.assertEqual(2, self.execute().exit_code)
        self.assertEqual(["busybox --list", "nmcli networking", "nmcli radio wifi",
                          "nmcli -t -e no -f DEVICE,TYPE,STATE device status", "ip -4 route get 192.0.2.10",
                          "iw dev test0 info", "iw phy phy1 info"], self.commands)
        self.assertEqual("other", self.gateway.fields["wifi_sta_config"]["ssid"])
        self.assertFalse(self.gateway.hotspot_calls)

    def test_saved_wifi_profile_still_requires_fresh_control(self) -> None:
        self.gateway.fields["wifi_sta_config"] = {"ssid": "Test:AP"}
        self.observations[0] = ("FAIL", "DUT enrollee probes")
        with patch.dict(os.environ, {"RUUVI_WPS_CONFIG": "obsolete-control.json"}):
            result: RunResult = self.execute()
        self.assertEqual(("PASS", "FAIL", 1), (result.outcomes["LAN"], result.outcomes["WPS"], result.exit_code))
        self.assertEqual(1, self.gateway.hotspot_calls.count(("POST", "/connect_wps")))
        self.assertNotIn("ROUTER'S WPS BUTTON", "\n".join(self.lines))
        self.assertIsNone(self.gateway.payload)
        self.assertTrue(self.gateway.fields["use_eth"])

    def test_repeated_run_records_distinct_fresh_controls(self) -> None:
        self.assertEqual(0, self.execute().exit_code)
        self.states = ["idle"]
        self.controls = (0, [1.0], False)
        self.assertEqual(2, self.execute().exit_code)
        self.assertEqual(2, self.gateway.hotspot_calls.count(("POST", "/connect_wps")))
        self.assertEqual(2, len(list((self.root / "logs").glob("wps-control-*/wps-active.pcapng"))))

    def test_no_eligible_adapter(self) -> None:
        self.stations = "wlan0:wifi:connected"
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("No suitable Wi-Fi adapter", "\n".join(self.lines))
        self.assertFalse(self.gateway.hotspot_calls)

    def test_no_matching_access_point(self) -> None:
        self.aps = f"2422 MHz:{ROUTER}:90:Other\n5200 MHz:02:00:00:00:00:bc:70:Test:AP"
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("No visible 2.4 GHz", "\n".join(self.lines))
        self.assertFalse(self.gateway.hotspot_calls)

    def test_failed_access_point_query_preserves_adapter_state(self) -> None:
        self.errors = ["FREQ,BSSID,SIGNAL,SSID"]
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("Cannot list access points on test0", "\n".join(self.lines))
        self.assertFalse(any("managed no" in cmd for cmd in self.commands))
        self.assertFalse(self.gateway.hotspot_calls)

    def test_multiple_eligible_adapters_require_terminal(self) -> None:
        self.terminal.isatty.return_value = False
        self.stations += "\nwlan1:wifi:disconnected"
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("interactive terminal", "\n".join(self.lines))
        self.terminal.readline.assert_not_called()
        self.assertFalse(any("managed no" in cmd for cmd in self.commands))

    def test_duplicate_network_requires_terminal(self) -> None:
        self.terminal.isatty.return_value = False
        self.aps += "\n2412 MHz:02:00:00:00:00:04:100:Test:AP"
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("Multiple choices for reference access point", "\n".join(self.lines))
        self.assertFalse(self.gateway.hotspot_calls)

    def test_selection_cancel_and_eof_do_not_take_over_adapter(self) -> None:
        reply: str
        for reply in ("q\n", ""):
            with self.subTest(reply=reply):
                self.terminal.readline.return_value = reply
                self.stations += "\nwlan1:wifi:disconnected"
                self.assertEqual(2, self.execute().exit_code)
                self.assertIn("Cancelled Wi-Fi adapter selection", "\n".join(self.lines))
                self.assertFalse(any("managed no" in cmd for cmd in self.commands))

    def test_interactive_selection_and_dut_only_with_transient_failures(self) -> None:
        self.stations = "wlan1:wifi:disconnected\n" + self.stations
        self.aps = "2412 MHz:02:00:00:00:00:04:100:Test:AP\n" + self.aps
        self.terminal.readline.side_effect = ["abc\n", "0\n", "2\n", "3\n", "2\n", "\n", "\n", "\n"]
        self.states = ["unknown", "idle"]
        self.errors = ["flush passive", "connect -w", "busybox udhcpc"]
        self.wrong_channel = 1
        self.assertEqual(0, self.execute().exit_code, self.lines)
        self.assertIn("iw dev wpsmon0 set freq 2412", self.commands)
        self.assertEqual(8, self.terminal.readline.call_count)
        self.assertIn("2. test0", "\n".join(self.lines))
        self.assertIn(f"2. {ROUTER}  Channel 3  2422 MHz  Signal 95%", "\n".join(self.lines))
        self.assertIn("nmcli device set test0 managed no", self.commands)
        self.assertFalse(any("device set wlan1" in cmd for cmd in self.commands))
        self.assertIn(f"Using reference AP {ROUTER}", next((self.root / "logs").glob("*.log")).read_text())
        self.assertFalse(self.errors)
        self.assertNotIn("ROUTER'S WPS BUTTON", "\n".join(self.lines))
        self.assertEqual(3, self.commands[:self.commands.index("iw dev test0 interface add wpsmon0 type monitor")]
                         .count("ip link set dev test0 up"))

    def test_configure_requires_terminal_before_adapter_takeover(self) -> None:
        self.terminal.isatty.return_value = False
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("interactive terminal", "\n".join(self.lines))
        self.assertFalse(any("managed no" in cmd for cmd in self.commands))
        self.terminal.readline.assert_not_called()

    def test_configure_wait_does_not_consume_discovery_deadline(self) -> None:
        elapsed: float = 0.0

        def confirm() -> str:
            nonlocal elapsed
            self.assertIn("PRESS CONFIGURE", self.lines[-1])
            self.assertIn("Press Enter", self.lines[-1])
            elapsed += 300.0
            return "\n"

        self.terminal.readline.side_effect = confirm
        with patch.object(wps.time, "monotonic", side_effect=lambda: elapsed):
            self.assertEqual(0, self.execute().exit_code, self.lines)
        self.assertEqual(3, self.terminal.readline.call_count)
        evidence: str = next((self.root / "logs").glob("*.log")).read_text()
        self.assertEqual(3, evidence.count("CONFIGURE CONFIRMED"))
        self.assertLess(evidence.index("CONFIGURE CONFIRMED"), evidence.index("Searching for the gateway"))

    def test_configure_rejects_text_and_eof_without_starting_discovery(self) -> None:
        self.terminal.readline.side_effect = ["unintended_input\n", ""]
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual("NOT RUN", result.outcomes["Ethernet recovery"])
        self.assertEqual(2, self.terminal.readline.call_count)
        self.assertEqual(1, sum("PRESS CONFIGURE" in line for line in self.lines))
        self.assertNotIn("Searching for the gateway", "\n".join(self.lines))
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])
        evidence: str = next((self.root / "logs").glob("*.log")).read_text()
        self.assertNotIn("unintended_input", evidence)
        self.assertNotIn("CONFIGURE CONFIRMED", evidence)

    def test_interrupt_at_final_configure_prompt_reports_unverified_recovery(self) -> None:
        self.terminal.readline.side_effect = ["\n", "\n", KeyboardInterrupt]
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertIn("recovery unverified", result.recovery_message or "")
        self.assertTrue(self.gateway.wifi)
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_handoff_failure_stops_after_four_attempts(self) -> None:
        self.errors = ["flush passive"] * 4
        self.assertEqual(2, self.execute().exit_code)
        self.assertEqual(4, self.commands.count("ip link set dev test0 up"))
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_link_handoff_and_slow_read_still_require_two_fresh_scans(self) -> None:
        self.link_down = True
        self.read_timeouts = 1
        self.assertEqual(0, self.execute().exit_code, self.lines)
        initial: list[str] = self.commands[:self.commands.index("iw dev test0 interface add wpsmon0 type monitor")]
        self.assertEqual(["trigger", "trigger", "dump", "dump", "trigger", "dump"],
                         [cmd.split()[4] for cmd in initial if cmd.startswith("iw dev test0 scan ")])
        self.assertIn("ENETDOWN", "\n".join(self.lines))
        self.assertIn("Retrying the read once", "\n".join(self.lines))

    def test_unconfirmed_completion_cannot_reuse_cached_results(self) -> None:
        self.wait_for_scan.side_effect = subprocess.TimeoutExpired(["iw", "event", "completion"], 18)
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("completion event", "\n".join(self.lines))
        self.assertNotIn("iw dev test0 scan dump", self.commands)
        self.assertFalse(self.gateway.hotspot_calls)

    def test_repeated_read_timeouts_are_distinct_from_missing_scan_events(self) -> None:
        self.read_timeouts = 8
        self.assertEqual(2, self.execute().exit_code)
        self.assertEqual(4, self.wait_for_scan.call_count)
        self.assertEqual(8, self.commands.count("iw dev test0 scan dump"))
        self.assertIn("reading completed scan results", "\n".join(self.lines))
        self.assertNotIn("PRESS CONFIGURE", "\n".join(self.lines))

    def test_unknown_phy_channels_use_default_passive_scan(self) -> None:
        self.phy_bands = ""
        self.assertEqual(0, self.execute().exit_code, self.lines)
        self.assertIn("iw dev test0 scan trigger flush passive", self.commands)

    def test_closure_deadline_preserves_scan_timeout_before_fourth_attempt(self) -> None:
        self.closure_scans = [None, None, None]
        with patch.object(wps.time, "monotonic", side_effect=[0.0, 0.0, 19.0, 38.0, 57.0]):
            result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual("NOT RUN", result.outcomes["Ethernet recovery"])
        error: str = next(line for line in self.lines if line.startswith("Bench ERROR"))
        self.assertIn("timed out after 18 seconds", error)
        self.assertNotIn("PRESS CONFIGURE", "\n".join(self.lines))
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_closure_retries_stalled_scans_on_a_fresh_link(self) -> None:
        self.one_scan_per_link = True
        self.assertEqual(0, self.execute().exit_code, self.lines)
        monitor_index: int = self.commands.index("iw dev test0 interface add wpsmon0 type monitor")
        before_monitor: list[str] = self.commands[:monitor_index]
        scans: list[int] = [i for i, cmd in enumerate(before_monitor) if cmd.endswith("flush passive")]
        # One completed scan, one timeout, then two independent successes.
        self.assertEqual(4, len(scans))
        self.assertNotIn("ip link set dev test0 down", before_monitor[scans[0]:scans[1]])
        index: int
        for index in (2, 3):
            self.assertEqual(["ip link set dev test0 down", "ip link set dev test0 up"],
                             before_monitor[scans[index] - 2:scans[index]])
        self.assertEqual(1, sum("timed out after 18 seconds" in line for line in self.lines))
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_first_scan_followed_by_three_timeouts_never_confirms_closure(self) -> None:
        self.phy_bands = ""
        self.closure_scans = [f"BSS {ROUTER}(on test0)\n\tfreq: 2422\n\tSSID: Test:AP\n", None, None, None]
        with patch.object(wps.time, "monotonic", side_effect=[0.0, 0.0, 13.45, 32.48, 51.52, 70.55]):
            result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual(4, self.commands.count("iw dev test0 scan trigger flush passive"))
        self.assertEqual("NOT RUN", result.outcomes["Ethernet recovery"])
        self.assertNotIn("PRESS CONFIGURE", "\n".join(self.lines))
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_closure_requires_two_consecutive_observations_after_each_interruption(self) -> None:
        reference: str = f"BSS {ROUTER}(on test0)\n\tfreq: 2422\n\tSSID: Test:AP\n"
        neighbor: str = "BSS 02:00:00:00:00:bc(on test0)\n\tfreq: 2412\n\tSSID: unrelated_network\n"
        self.closure_scans = [reference, reference + self.hotspot, reference, neighbor, reference, None,
                              reference, reference]
        self.assertEqual(0, self.execute().exit_code, self.lines)
        monitor_index: int = self.commands.index("iw dev test0 interface add wpsmon0 type monitor")
        before_monitor: list[str] = self.commands[:monitor_index]
        self.assertEqual(8, sum(cmd.endswith("flush passive") for cmd in before_monitor))
        output: str = "\n".join(self.lines)
        self.assertIn("setup hotspot visible on 2412 MHz", output)
        self.assertIn("reference AP missing", output)
        self.assertIn("timed out after 18 seconds", output)
        self.assertNotIn("unrelated_network", output)
        self.assertNotIn("unrelated_network", next((self.root / "logs").glob("*.log")).read_text())

    def test_closure_deadline_reports_missing_reference_or_visible_hotspot(self) -> None:
        reference: str = f"BSS {ROUTER}(on test0)\n\tfreq: 2422\n\tSSID: Test:AP\n"
        sample: str
        expected: str
        for sample, expected in (
            ("", "reference AP missing"),
            (reference.replace("2422", "2412"), "reference AP on 2412 MHz, expected 2422 MHz"),
            (reference + self.hotspot, "setup hotspot visible on 2412 MHz"),
            (reference, "setup hotspot absent (1/2)"),
        ):
            with self.subTest(expected=expected), patch.object(wps.time, "monotonic", side_effect=[0.0, 0.0, 60.0]):
                self.lines.clear()
                self.closure_scans = [sample]
                self.assertEqual(2, self.execute().exit_code)
                error: str = next(line for line in self.lines if line.startswith("Bench ERROR"))
                self.assertIn(expected, error)
                self.assertNotIn("PRESS CONFIGURE", "\n".join(self.lines))
                self.assertFalse(self.gateway.hotspot_calls)

    def test_transient_hotspot_scan_timeout_retries_without_disconnecting(self) -> None:
        self.discovery_timeouts = 1
        self.assertEqual(0, self.execute().exit_code, self.lines)
        self.assertNotIn("iw dev test0 disconnect", self.commands)
        self.assertIn("timed out after 18 seconds", "\n".join(self.lines))

    def test_hotspot_scan_timeouts_stop_before_association_or_dhcp(self) -> None:
        self.discovery_timeouts = 4
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual(0, self.discovery_timeouts)
        self.assertEqual("NOT RUN", result.outcomes["Ethernet recovery"])
        self.assertEqual("NOT RUN", result.outcomes["LAN"])
        self.assertEqual("ERROR", result.outcomes["WPS"])
        error: str = next(line for line in self.lines if line.startswith("Bench ERROR"))
        self.assertIn("discovery", error)
        self.assertIn("timed out after 18 seconds", error)
        self.assertNotIn("lease", error)
        self.assertFalse(any("connect -w" in cmd or "udhcpc" in cmd or "disconnect" in cmd for cmd in self.commands))
        self.assertFalse(self.gateway.hotspot_calls)
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_association_failure_is_distinct_from_dhcp_failure(self) -> None:
        self.errors = ["connect -w"] * 16
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertIn("association", "\n".join(self.lines))
        self.assertFalse(any("udhcpc" in cmd for cmd in self.commands))
        self.assertFalse(self.gateway.hotspot_calls)

    def test_dhcp_failure_after_association_requires_ethernet_check(self) -> None:
        self.errors = ["busybox udhcpc"] * 16
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertIn("DHCP", "\n".join(self.lines))
        self.assertIn("Check Ethernet", result.recovery_message or "")
        self.assertFalse(self.gateway.hotspot_calls)

    def test_missing_dhcp_client_precedes_prompts(self) -> None:
        self.no_dhcp = True
        self.assertEqual(2, self.execute().exit_code)
        self.assertNotIn("PRESS", "\n".join(self.lines))
        self.assertEqual(["busybox --list"], self.commands)

    def test_wrong_subnet_never_installed(self) -> None:
        self.lease = "192.0.2.2"
        self.assertEqual(2, self.execute().exit_code)
        self.assertFalse(any("address add" in cmd for cmd in self.commands))
        self.assertFalse(self.gateway.hotspot_calls)

    def test_ambiguous_setup_hotspot(self) -> None:
        self.hotspot += self.hotspot.replace(SETUP_AP, "02:00:00:00:00:05")
        self.assertEqual(2, self.execute().exit_code)
        self.assertFalse(any("connect -w" in cmd for cmd in self.commands))

    def test_wrong_device_stops_before_wps(self) -> None:
        self.gateway.wrong_identity = True
        self.assertEqual(2, self.execute().exit_code)
        self.assertEqual([("GET", "/info.json")], self.gateway.hotspot_calls)

    def test_wrong_recovery_identity_prevents_mutation(self) -> None:
        self.gateway.wrong_recovery = True
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.assertIn("recovery unverified", result.recovery_message or "")

    def test_interrupted_capture_still_recovers(self) -> None:
        self.stop_capture = True
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertFalse(self.gateway.wps_active)
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_lost_wps_reply_triggers_recovery(self) -> None:
        self.gateway.lost = "/connect_wps"
        self.assertEqual(2, self.execute().exit_code)
        self.assertFalse(self.gateway.wps_active)
        self.assertIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)

    def test_lost_station_reply_triggers_recovery(self) -> None:
        self.gateway.lost = "/connect.json"
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertTrue(self.gateway.fields["use_eth"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        self.assertEqual("NOT RUN", result.outcomes["Wi-Fi LAN"])

    def test_unexpected_ethernet_change_blocks_handoff(self) -> None:
        self.gateway.corrupt_recovery = True
        result: RunResult = self.execute()
        self.assertEqual(0, self.gateway.empty_saves)
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertEqual(2, result.exit_code)
        self.assertFalse(any("-p" in cmd for cmd in self.nmap.calls))

    def test_empty_save_must_be_followed_by_authenticated_readback(self) -> None:
        self.gateway.corrupt_save = True
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual(1, self.gateway.empty_saves)
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertFalse(any("-p" in cmd for cmd in self.nmap.calls))

    def test_failure_of_short_timer_save_prevents_pass(self) -> None:
        self.gateway.lost = "/ruuvi.json"
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual(1, self.gateway.empty_saves)
        self.assertTrue(self.gateway.fields["use_eth"])
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_empty_save_does_not_replace_hotspot_closure_checks(self) -> None:
        self.lingering_hotspot = 3
        self.assertEqual(0, self.execute().exit_code, self.lines)
        self.assertEqual(0, self.lingering_hotspot)
        # Eight closure checks, three extra while the hotspot lingers, and five joins.
        self.assertEqual(16, sum(cmd.endswith("flush passive") for cmd in self.commands))

    def test_no_dut_probes_in_control_prevents_pass(self) -> None:
        self.controls = (0, [1.0], False)
        self.assertEqual(2, self.execute().exit_code)
        self.assertFalse(self.gateway.wps_active)
        self.assertFalse(any("-p" in cmd for cmd in self.nmap.calls))

    def test_wps_timer_refresh_precedes_short_control_and_is_not_repeated_after_close(self) -> None:
        result: RunResult = self.execute()
        self.assertEqual("PASS", result.verdict, self.lines)
        calls: list[tuple[str, str]] = self.gateway.hotspot_calls
        start: int = calls.index(("POST", "/connect_wps"))
        self.assertEqual([("GET", "/ruuvi.json"), ("POST", "/connect_wps"), ("GET", "/ruuvi.json"),
                          ("GET", "/info.json"), ("DELETE", "/connect.json"), ("GET", "/ruuvi.json")],
                         calls[start - 1:start + 5])
        self.assertEqual([("GET", "/info.json"), ("GET", "/info.json"), None],
                         [calls[i + 1] if i + 1 < len(calls) else None for i, cmd in enumerate(calls)
                          if cmd == ("POST", "/ruuvi.json") and (i + 1 == len(calls) or calls[i + 1][0] == "GET")])
        output: str = "\n".join(self.lines)
        refresh: int = output.index("Refreshed the 60-second setup timer")
        self.assertLess(output.index("Starting WPS on the gateway"), refresh)
        self.assertLess(refresh, output.index("Tuning wpsmon0", refresh))
        self.assertEqual(1, output.count("Refreshed the 60-second setup timer"))
        self.assertEqual(3, self.terminal.readline.call_count)
        captures: list[str] = [cmd for cmd in self.commands if "probe-req" in cmd]
        self.assertEqual(1, len(captures))
        self.assertIn("duration:6 ", captures[0])
        self.assertEqual(2, self.control_checks.call_count)
        self.assertEqual({"timeout": 3}, self.control_checks.call_args_list[0].kwargs)

    def test_wps_timer_refresh_timeout_keeps_control_and_recovery(self) -> None:
        self.gateway.refresh_timeout = True
        result: RunResult = self.execute()
        self.assertEqual("PASS", result.verdict, self.lines)
        self.assertIn("Could not confirm the setup timer refresh", "\n".join(self.lines))
        calls: list[tuple[str, str]] = self.gateway.hotspot_calls
        start: int = calls.index(("POST", "/connect_wps"))
        self.assertEqual([("GET", "/ruuvi.json"), ("GET", "/info.json")], calls[start + 1:start + 3])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_partial_control_retains_both_sections_for_validation(self) -> None:
        self.control_checks.side_effect = [(0, [1.0], False), self.controls]
        result: RunResult = self.execute()
        self.assertEqual("PASS", result.verdict, self.lines)
        captures: list[str] = [cmd for cmd in self.commands if "probe-req" in cmd]
        self.assertEqual(2, len(captures))
        self.assertIn("duration:6 ", captures[0])
        self.assertIn("duration:12 ", captures[1])
        path: Path = next((self.root / "logs").glob("wps-control-*/wps-active.pcapng"))
        self.assertEqual(b"simulated radiotap" * 2, path.read_bytes())
        self.assertEqual(1, self.gateway.hotspot_calls.count(("POST", "/connect_wps")))

    def test_slow_control_preview_does_not_bypass_final_validation(self) -> None:
        self.control_checks.side_effect = [subprocess.TimeoutExpired("tshark", 3), (0, [1.0], False)]
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual("ERROR", result.outcomes["WPS positive control"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        self.assertEqual(2, sum("probe-req" in cmd for cmd in self.commands))
        self.assertFalse(any("-p" in cmd for cmd in self.nmap.calls))

    def test_ambiguous_early_control_stops_and_recovers(self) -> None:
        self.control_checks.side_effect = [(1, [1.0], True)]
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        self.assertIn("Ambiguous frames", "\n".join(self.lines))
        self.assertFalse(self.gateway.wps_active)
        self.assertEqual(1, sum("probe-req" in cmd for cmd in self.commands))

    def test_existing_router_window_and_hotspot_reopen(self) -> None:
        self.states = ["pbc", "idle", "unknown", "idle", "idle"]
        self.reopen = 16
        self.assertEqual(0, self.execute().exit_code, self.lines)
        output: str = "\n".join(self.lines)
        self.assertIn("reopen setup", output)
        self.assertLess(output.index("WPS pairing is active on the router"), output.index("PRESS CONFIGURE"))
        self.assertNotIn("both buttons", output.lower())
        self.assertEqual(4, self.terminal.readline.call_count)
        self.assertFalse(self.states)

    def test_recovery_falls_back_to_full_scan_when_last_channel_is_empty(self) -> None:
        self.reopen = 1
        self.assertEqual(0, self.execute().exit_code, self.lines)
        start: int = self.commands.index("iw dev test0 scan trigger freq 2412 flush passive")
        self.assertEqual("iw dev test0 scan trigger freq 2412 2422 2467 flush passive", self.commands[start + 3])
        self.assertEqual(3, self.terminal.readline.call_count)

    def test_hotspot_expiry_after_dhcp_reopens_without_restarting_wps(self) -> None:
        self.gateway.unreachable_recovery_reads = 3
        self.gateway.expire_on_recovery = True
        result: RunResult = self.execute()
        self.assertEqual("PASS", result.verdict, self.lines)
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        self.assertEqual(4, self.terminal.readline.call_count)
        output: str = "\n".join(self.lines)
        self.assertIn("Setup hotspot closed after DHCP", output)
        self.assertIn("reopen setup for Ethernet recovery", output)
        self.assertNotIn("RETRY ETHERNET RECOVERY", output)
        calls: list[tuple[str, str]] = self.gateway.hotspot_calls
        self.assertEqual(1, calls.count(("POST", "/connect_wps")))
        start: int = calls.index(("POST", "/connect_wps")) + 1
        self.assertEqual([("GET", "/ruuvi.json")] + [("GET", "/info.json")] * 4 + [("DELETE", "/connect.json")],
                         calls[start:start + 6])
        release: str = "ip -4 address del 10.10.0.2/32 peer 10.10.0.1/32 dev test0"
        dropped: int = self.commands.index(release, self.commands.index(release) + 1)
        next_join: int = self.commands.index(f"iw dev test0 connect -w Configure Ruuvi Gateway EEFF 2412 {SETUP_AP}",
                                             dropped)
        # Two complete scans establish closure, then a fresh search after CONFIGURE.
        self.assertEqual(3, self.commands[dropped:next_join].count("iw dev test0 scan dump"))

    def test_recovery_read_failure_rejoins_visible_hotspot_without_prompt(self) -> None:
        self.gateway.unreachable_recovery_reads = 3
        result: RunResult = self.execute()
        self.assertEqual("PASS", result.verdict, self.lines)
        self.assertEqual(3, self.terminal.readline.call_count)
        self.assertIn("stopped responding after DHCP", "\n".join(self.lines))
        self.assertEqual(6, sum(cmd.startswith("busybox udhcpc") for cmd in self.commands))
        self.assertFalse(self.gateway.wps_active)

    def test_unreachable_identity_stops_after_one_automatic_and_one_operator_retry(self) -> None:
        self.gateway.unreachable_recovery_reads = 9
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertEqual(2, self.terminal.readline.call_count)
        self.assertEqual(1, sum("RETRY ETHERNET RECOVERY" in line for line in self.lines))
        self.assertEqual(0, self.gateway.unreachable_recovery_reads)
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.assertFalse(any("-p" in cmd for cmd in self.nmap.calls))
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_changed_identity_after_hotspot_expiry_blocks_recovery_writes(self) -> None:
        self.gateway.unreachable_recovery_reads = 3
        self.gateway.expire_on_recovery = True
        self.gateway.wrong_recovery = True
        result: RunResult = self.execute()
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertEqual(2, self.terminal.readline.call_count)
        self.assertIn("Hotspot identity or firmware differs", "\n".join(self.lines))
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.assertEqual(1, self.gateway.hotspot_calls.count(("POST", "/connect_wps")))

    def test_recovery_waits_for_complete_link_before_dhcp(self) -> None:
        self.recovery_links = ["Not connected.\n", f"Connected to {SETUP_AP} (on test0)\n\tfreq: 2412\n"]
        self.assertEqual(0, self.execute().exit_code, self.lines)
        start: int = self.commands.index("iw dev test0 scan trigger freq 2412 flush passive")
        self.assertEqual(["iw dev test0 link"] * 3, self.commands[start + 3:start + 6])
        self.assertTrue(self.commands[start + 6].startswith("busybox udhcpc"))
        self.assertNotIn("iw dev test0 disconnect", self.commands)
        self.assertEqual(2, self.sleeps.count(0.5))
        evidence: str = next((self.root / "logs").glob("*.log")).read_text()
        self.assertIn("not connected", evidence)
        self.assertIn("missing SSID", evidence)

    def test_recovery_rejects_conflicting_links_without_leasing_or_logging_other_ssids(self) -> None:
        valid: str = f"Connected to {SETUP_AP} (on test0)\n\tSSID: Configure Ruuvi Gateway EEFF\n\tfreq: 2412\n"
        self.recovery_links = [valid.replace(SETUP_AP, ROUTER),
                               valid.replace("Configure Ruuvi Gateway EEFF", "unrelated_network"),
                               valid.replace("2412", "2422")]
        self.assertEqual(0, self.execute().exit_code, self.lines)
        start: int = self.commands.index("iw dev test0 scan trigger freq 2412 flush passive")
        checks: list[int] = [i for i, cmd in enumerate(self.commands) if i > start and cmd == "iw dev test0 link"]
        index: int
        for index in checks[:3]:
            self.assertEqual("iw dev test0 disconnect", self.commands[index + 1])
        self.assertTrue(self.commands[checks[3] + 1].startswith("busybox udhcpc"))
        output: str = "\n".join(self.lines)
        self.assertIn("BSSID mismatch", output)
        self.assertIn("SSID mismatch", output)
        self.assertIn("frequency mismatch", output)
        self.assertNotIn("unrelated_network", output)
        self.assertNotIn("unrelated_network", next((self.root / "logs").glob("*.log")).read_text())

    def test_recovery_connect_failure_with_zero_exit_rechecks_channel_before_dhcp(self) -> None:
        self.recovery_connect_results = [f"failed to connect to {SETUP_AP}, status: 17: rejected\n"]
        self.assertEqual(0, self.execute().exit_code, self.lines)
        scan: str = "iw dev test0 scan trigger freq 2412 flush passive"
        start: int = self.commands.index(scan)
        retry: int = self.commands.index(scan, start + 1)
        self.assertIn("iw dev test0 disconnect", self.commands[start:retry])
        self.assertFalse(any(cmd.startswith("busybox udhcpc") for cmd in self.commands[start:retry]))
        self.assertIn("iw reported connection failure (status 17)", "\n".join(self.lines))

    def test_inconclusive_recovery_preserves_link_failure_and_retries_after_enter(self) -> None:
        self.recovery_scans = [None, self.hotspot, None, ""]
        self.recovery_links = ["Not connected.\n"] * 5
        with patch.object(wps.time, "monotonic", side_effect=lambda: 0.0 if self.recovery_scans else 66.0):
            result: RunResult = self.execute()
        self.assertEqual(0, result.exit_code, self.lines)
        self.assertEqual(4, self.terminal.readline.call_count)
        output: str = "\n".join(self.lines)
        self.assertIn("Last join attempt: Could not verify the setup hotspot association", output)
        self.assertIn("not connected", output)
        self.assertFalse(self.recovery_links)
        self.assertIn("RETRY ETHERNET RECOVERY", output)
        self.assertIn("If it is open or you are unsure", output)
        self.assertEqual(3, output.count("PRESS CONFIGURE"))
        cancel: int = self.gateway.hotspot_calls.index(("DELETE", "/connect.json"))
        self.assertEqual(("GET", "/info.json"), self.gateway.hotspot_calls[cancel - 1])
        self.assertEqual(1, self.gateway.hotspot_calls.count(("POST", "/connect_wps")))
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_recovery_scan_timeouts_allow_only_one_confirmed_retry(self) -> None:
        self.recovery_scans.extend([None] * 8)
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual(2, self.terminal.readline.call_count)
        self.assertEqual(1, sum("RETRY ETHERNET RECOVERY" in line for line in self.lines))
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertNotIn(("DELETE", "/connect.json"), self.gateway.hotspot_calls)
        self.assertEqual("nmcli device set test0 managed yes autoconnect yes", self.commands[-1])

    def test_eof_at_recovery_retry_stops_without_sending_configuration(self) -> None:
        self.recovery_scans = [None, None, None, None]
        self.terminal.readline.side_effect = ["\n", ""]
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertIn("recovery unverified", result.recovery_message or "")
        self.assertEqual([("POST", "/connect_wps"), ("GET", "/ruuvi.json")], self.gateway.hotspot_calls[-2:])

    def test_recovery_cannot_rejoin(self) -> None:
        self.reopen = 32
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertIn("recovery unverified", result.recovery_message or "")

    def test_no_reference_beacons_stops_before_buttons(self) -> None:
        self.states = ["unknown"] * 15
        self.assertEqual(2, self.execute().exit_code)
        self.assertFalse(self.states)
        self.assertNotIn("PRESS", "\n".join(self.lines))

    def test_wrong_monitor_channel_stops_before_capture(self) -> None:
        self.wrong_channel = 6
        self.assertEqual(2, self.execute().exit_code)
        self.assertFalse(any(cmd.startswith("dumpcap") for cmd in self.commands))

    def test_cached_channel_one_retries_via_six(self) -> None:
        self.reference_mhz = 2412
        self.aps = self.aps.replace("2422", "2412")
        self.wrong_channel = 1
        self.gateway.wrong_identity = True
        self.assertEqual(2, self.execute().exit_code)
        self.assertIn("iw dev wpsmon0 set freq 2437", self.commands)
        self.assertEqual([("GET", "/info.json")], self.gateway.hotspot_calls)

    def test_accidental_enrolment_cannot_be_accepted_as_lab_provisioning(self) -> None:
        self.gateway.enrolled = True
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual("ERROR", result.outcomes["Ethernet recovery"])
        self.assertTrue(self.gateway.fields["use_eth"])
        self.assertFalse(any("-p" in cmd for cmd in self.nmap.calls))

    def test_ambiguous_wifi_observation_preserves_lan_and_cleanup(self) -> None:
        self.observations[1] = ("ERROR", "insufficient beacon coverage")
        result: RunResult = self.execute()
        self.assertEqual(("PASS", "ERROR", 2), (result.outcomes["LAN"], result.outcomes["WPS"], result.exit_code))
        self.assertEqual("PASS", result.outcomes["Wi-Fi NTP configuration restoration"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        self.assertTrue(self.gateway.fields["use_eth"])

    def test_ethernet_single_filtered_port_resolves_before_wifi(self) -> None:
        self.nmap.port_history["192.0.2.10", "tcp", 12345] = ["filtered", "closed"]
        result: RunResult = self.execute()
        self.assertEqual(("PASS", 0), (result.verdict, result.exit_code), self.lines)
        self.assertEqual("PASS", result.outcomes["Ethernet TCP coverage"])
        self.assertEqual("PASS", result.outcomes["Wi-Fi LAN"])
        self.assertEqual("PASS", result.outcomes["WPS"])
        self.assertEqual(28, sum(line.startswith("[Step ") for line in self.lines))
        targeted: list[tuple[str, ...]] = [cmd for cmd in self.nmap.calls if "-p" in cmd and "1-65535" not in cmd]
        self.assertEqual(1, len(targeted))
        retry: tuple[str, ...] = targeted[0]
        self.assertEqual("192.0.2.10", retry[-1])
        self.assertIn("-sT", retry)
        self.assertEqual("12345", retry[retry.index("-p") + 1])
        self.assertEqual("5ms", retry[retry.index("--scan-delay") + 1])
        self.assertEqual("120s", retry[retry.index("--host-timeout") + 1])
        self.assertIn("Ethernet TCP recheck 1/2 for 1 unresolved port (12345).", self.lines)
        evidence: str = next((self.root / "logs").glob("*.log")).read_text(encoding="utf-8")
        self.assertIn("Ethernet TCP recheck 1/2 REMAINING: []", evidence)
        self.assertIn('"independently_resolved": [12345]', evidence)

    def test_persistent_ethernet_filter_reports_port_and_skips_wifi(self) -> None:
        self.nmap.port_history["192.0.2.10", "tcp", 12345] = ["filtered"] * 3
        self.nmap.port_history["192.0.2.10", "tcp", 12346] = ["filtered", "closed"]
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual(["1-65535", "12345,12346", "12345", "1-65535"],
                         [cmd[cmd.index("-p") + 1] for cmd in self.nmap.calls if "-p" in cmd])
        self.assertEqual("ERROR", result.outcomes["Ethernet TCP coverage"])
        self.assertEqual("PASS", result.outcomes["Ethernet WPS"])
        self.assertEqual("PASS", result.outcomes["Ethernet NTP configuration restoration"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        self.assertEqual("NOT RUN", result.outcomes["Wi-Fi LAN"])
        self.assertEqual("NOT RUN", result.outcomes["Wi-Fi WPS"])
        self.assertEqual("ERROR", result.outcomes["WPS"])
        self.assertEqual(1, self.terminal.readline.call_count)
        output: str = "\n".join(self.lines)
        self.assertIn("1 filtered TCP port (12345).", output)
        self.assertIn("Skipping Wi-Fi", output)
        self.assertNotIn("undocumented listener FAIL", output)
        evidence: str = next((self.root / "logs").glob("*.log")).read_text(encoding="utf-8")
        self.assertIn('"unresolved_filtered": [12345]', evidence)

    def test_ethernet_recheck_requires_probed_http(self) -> None:
        self.nmap.port_history["192.0.2.10", "tcp", 80] = ["filtered", "open"]
        self.nmap.http_methods["192.0.2.10"] = "table"
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("PASS", result.outcomes["Ethernet TCP coverage"])
        self.assertEqual("ERROR", result.outcomes["Ethernet documented HTTP listener"])
        self.assertIn("method=table", "\n".join(self.lines))

    def test_ethernet_recheck_confirms_new_listener_before_failure(self) -> None:
        self.nmap.port_history["192.0.2.10", "tcp", 12345] = ["filtered", "open", "open"]
        result: RunResult = self.execute()
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code))
        self.assertFalse(self.nmap.port_history["192.0.2.10", "tcp", 12345])
        self.assertEqual("FAIL", result.outcomes["Ethernet TCP undocumented listeners"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_ethernet_count_only_filter_is_never_guessed(self) -> None:
        self.nmap.tcp_filtered_count = 1
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["Ethernet TCP coverage"])
        self.assertIn("omitted individual port numbers", "\n".join(self.lines))
        self.assertEqual(["1-65535"] * 2, [cmd[cmd.index("-p") + 1] for cmd in self.nmap.calls if "-p" in cmd])

    def test_wifi_rechecks_only_unresolved_ports_and_keeps_original_sntp_evidence(self) -> None:
        wifi: str = "192.0.2.12"
        tcp: list[int] = list(range(1000, 1084))
        udp: list[int] = list(range(2000, 2021))
        self.nmap.port_history.update({(wifi, "tcp", p): ["filtered", "closed"] for p in tcp})
        self.nmap.port_history.update({(wifi, "udp", p): ["closed|filtered", "closed"] for p in udp})
        self.nmap.port_history[wifi, "tcp", 1000] = ["filtered", "filtered", "closed"]
        self.nmap.port_history[wifi, "udp", 2000] = ["closed|filtered", "open|filtered", "closed"]
        self.nmap.port_history[wifi, "udp", 5353] = ["open|filtered"]
        self.nmap.port_history[wifi, "udp", 62922] = ["closed|filtered"]
        result: RunResult = self.execute()
        self.assertEqual(("PASS", 0), (result.verdict, result.exit_code), self.lines)
        self.assertTrue(all(not states for states in self.nmap.port_history.values()))
        scans: list[tuple[str, ...]] = [cmd for cmd in self.nmap.calls if "-p" in cmd]
        self.assertEqual([
            ("192.0.2.10", "tcp", "1-65535", "5ms", "600s"),
            ("192.0.2.10", "udp", "1-65535", "5ms", "1800s"),
            (wifi, "tcp", "1-65535", "8ms", "2700s"),
            (wifi, "tcp", ",".join(map(str, tcp)), "8ms", "120s"),
            (wifi, "tcp", "1000", "8ms", "120s"),
            (wifi, "udp", "1-65535", "8ms", "3600s"),
            (wifi, "udp", ",".join(map(str, udp)), "8ms", "120s"),
            (wifi, "udp", "2000", "8ms", "120s"),
        ], [(cmd[-1], "tcp" if "-sT" in cmd else "udp", cmd[cmd.index("-p") + 1],
             cmd[cmd.index("--scan-delay") + 1], cmd[cmd.index("--host-timeout") + 1]) for cmd in scans])
        self.assertNotIn("-d3", scans[0])
        self.assertTrue(all("-d3" in cmd for cmd in scans[2:]))
        self.assertIn("Wi-Fi TCP and UDP minimum delay: 7.5 ms (Nmap uses 8 ms between probes).", self.lines)
        evidence: str = next((self.root / "logs").glob("*.log")).read_text(encoding="utf-8")
        self.assertIn('"filtered_count": 84', evidence)
        self.assertIn('"closed_filtered_count": 22', evidence)
        self.assertIn("Wi-Fi TCP recheck 1/2 REMAINING: [1000]", evidence)
        self.assertIn("Wi-Fi UDP recheck 1/2 REMAINING: [2000]", evidence)
        self.assertIn('"unresolved_closed_filtered": [62922]', evidence)
        self.assertEqual(3, self.terminal.readline.call_count)

    def test_wifi_coverage_errors_preserve_wps_verdicts_and_ethernet_recovery(self) -> None:
        self.nmap.port_history.update({("192.0.2.12", "tcp", p): ["filtered"] * 3 for p in range(1000, 1084)})
        self.nmap.port_history.update({("192.0.2.12", "udp", p): ["closed|filtered"] * 3 for p in range(2000, 2021)})
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("PASS", result.outcomes["Ethernet LAN"])
        self.assertEqual("ERROR", result.outcomes["Wi-Fi LAN"])
        self.assertEqual("ERROR", result.outcomes["Wi-Fi TCP coverage"])
        self.assertEqual("ERROR", result.outcomes["Wi-Fi UDP coverage"])
        self.assertEqual("PASS", result.outcomes["WPS"])
        self.assertEqual("PASS", result.outcomes["Wi-Fi NTP configuration restoration"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        output: str = "\n".join(self.lines)
        self.assertIn("84 filtered TCP ports", output)
        self.assertIn("1006, 1007, … see log", output)
        self.assertIn("22 unresolved closed|filtered", output)
        self.assertIn("62922/udp is listed as closed|filtered", output)
        self.assertNotIn("undocumented listener FAIL", output)
        self.assertTrue(all(not states for states in self.nmap.port_history.values()))

    def test_wifi_recheck_table_guess_cannot_confirm_http(self) -> None:
        self.nmap.port_history["192.0.2.12", "tcp", 80] = ["filtered", "open"]
        self.nmap.http_methods["192.0.2.12"] = "table"
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("PASS", result.outcomes["Ethernet documented HTTP listener"])
        self.assertEqual("PASS", result.outcomes["Wi-Fi TCP coverage"])
        self.assertEqual("ERROR", result.outcomes["Wi-Fi documented HTTP listener"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_wifi_recheck_requires_http_fingerprint_and_confirms_new_listeners(self) -> None:
        self.nmap.port_history = {
            ("192.0.2.12", "tcp", 80): ["filtered", "open"],
            ("192.0.2.12", "tcp", 1111): ["filtered", "open", "open"],
            ("192.0.2.12", "udp", 53): ["filtered", "open", "open"],
            ("192.0.2.12", "udp", 2000): ["open|filtered", "closed"],
        }
        result: RunResult = self.execute()
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code), self.lines)
        self.assertTrue(all(not states for states in self.nmap.port_history.values()))
        self.assertEqual("PASS", result.outcomes["Wi-Fi documented HTTP listener"])
        self.assertEqual("FAIL", result.outcomes["Wi-Fi TCP undocumented listeners"])
        self.assertEqual("FAIL", result.outcomes["Wi-Fi custom telemetry disabled"])
        self.assertEqual("FAIL", result.outcomes["Wi-Fi UDP undocumented listeners"])
        self.assertEqual("FAIL", result.outcomes["Wi-Fi hotspot servers disabled"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])
        evidence: str = next((self.root / "logs").glob("*.log")).read_text(encoding="utf-8")
        self.assertIn('"initial": "filtered", "port": 1111', evidence)
        self.assertIn('"initial": "indeterminate", "port": 53', evidence)

    def test_wifi_recheck_closed_mdns_without_a_direct_answer_fails(self) -> None:
        self.nmap.port_history["192.0.2.12", "udp", 5353] = ["open|filtered", "closed"]
        self.wifi_mdns.answer = False
        result: RunResult = self.execute()
        self.assertEqual(("192.0.2.12", 5353), self.wifi_mdns.destination)
        self.assertEqual(("FAIL", 1), (result.verdict, result.exit_code), self.lines)
        self.assertEqual("PASS", result.outcomes["Ethernet LAN"])
        self.assertEqual("FAIL", result.outcomes["Wi-Fi documented mDNS responder"])
        self.assertEqual("PASS", result.outcomes["Wi-Fi UDP coverage"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_wifi_does_not_reinterpret_an_unexpected_captured_source_state(self) -> None:
        self.nmap.port_history["192.0.2.12", "udp", 62922] = ["open|filtered"]
        self.nmap.port_history["192.0.2.12", "udp", 2000] = ["closed|filtered", "closed"]
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["Wi-Fi UDP coverage"])
        self.assertIn("62922/udp is not listed as closed|filtered", "\n".join(self.lines))
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_wifi_recheck_timeout_keeps_confirmed_finding_and_restores_ntp(self) -> None:
        self.nmap.port_history = {
            ("192.0.2.12", "udp", 53): ["open", "open"],
            ("192.0.2.12", "udp", 2000): ["open|filtered"],
        }
        self.nmap.failed_confirmation = ("udp", 2000)
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("FAIL", result.outcomes["Wi-Fi hotspot servers disabled"])
        self.assertEqual("FAIL", result.outcomes["Wi-Fi UDP undocumented listeners"])
        self.assertEqual("ERROR", result.outcomes["Wi-Fi UDP coverage"])
        self.assertEqual("PASS", result.outcomes["Wi-Fi NTP configuration restoration"])
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_wifi_does_not_guess_compressed_tcp_ids_or_repeat_a_large_udp_sweep(self) -> None:
        def confirm() -> str:
            if self.terminal.readline.call_count == 2:
                self.nmap.tcp_filtered_count = 84
            return "\n"

        self.terminal.readline.side_effect = confirm
        self.nmap.port_history.update({("192.0.2.12", "udp", p): ["filtered"] for p in range(2000, 2513)})
        result: RunResult = self.execute()
        self.assertEqual(("ERROR", 2), (result.verdict, result.exit_code))
        self.assertEqual("ERROR", result.outcomes["Wi-Fi TCP coverage"])
        self.assertEqual("ERROR", result.outcomes["Wi-Fi UDP coverage"])
        self.assertIn("omitted individual port numbers", "\n".join(self.lines))
        self.assertIn("513 unresolved ports exceed", "\n".join(self.lines))
        self.assertEqual(["1-65535"] * 4, [cmd[cmd.index("-p") + 1] for cmd in self.nmap.calls if "-p" in cmd])

    def test_wrong_wifi_channel_prevents_second_scan_and_restores_ethernet(self) -> None:
        self.reference_mhz = 2412
        self.aps = self.aps.replace("2422", "2412")
        result: RunResult = self.execute()
        self.assertEqual(2, result.exit_code)
        self.assertEqual("NOT RUN", result.outcomes["Wi-Fi LAN"])
        self.assertIn("different channel", "\n".join(self.lines))
        self.assertEqual("PASS", result.outcomes["Ethernet recovery"])

    def test_host_cleanup_failure_overrides_pass(self) -> None:
        self.errors = ["managed yes autoconnect"]
        result: RunResult = self.execute()
        self.assertEqual(("PASS", "PASS", 2), (result.outcomes["LAN"], result.outcomes["WPS"], result.exit_code))
        self.assertIn("managed yes", self.commands[-1])

    def test_status_requires_exact_active_transport_and_usable_address(self) -> None:
        status: dict[str, Any] = {"ssid": None, "urc": 0, "ip": "192.0.2.10"}
        self.assertEqual("192.0.2.10", target.connected_ip(status, None))
        self.assertIsNone(target.connected_ip(status, "Test:AP"))
        self.assertIsNone(target.connected_ip({**status, "urc": False}, None))
        self.assertIsNone(target.connected_ip({**status, "ip": "0.0.0.0"}, None))
        self.assertIsNone(target.connected_ip({"urc": 0, "ip": "192.0.2.10"}, None))


if __name__ == "__main__":
    unittest.main()
