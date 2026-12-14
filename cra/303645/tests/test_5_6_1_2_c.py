"""Live ETSI 5.6-1-2 Unit c Ethernet, Wi-Fi station and WPS checks."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType
from typing import Any, Callable, Iterator, Protocol, TextIO, cast

try:
    import requests
    from Crypto.PublicKey import ECC
    from requests.adapters import HTTPAdapter
except ImportError as dependency_error:
    dependency_error: ImportError
    if __name__ != "__main__":
        raise
    print(f"Python dependency error: {dependency_error}. From cra/303645/tests, run as your regular user:\n"
          "  .venv/bin/python -m pip install --requirement requirements.txt\n"
          "Then run sudo .venv/bin/python test_5_6_1_2_c.py")
    raise SystemExit(2) from dependency_error

import wps_observation
from lib.config import (
    AUTHENTICATION_DEFAULT_FIELDS,
    FACTORY_RESET_MESSAGE,
    OCTETS_6_RE,
    default_config_values,
    load_dut_config,
)
from lib.errors import GatewayAuthenticationModeError, GatewayConnectionError, InvalidSetup
from lib.evidence import AssertionEvidence, EvidenceLog, format_utc, utc_now
from lib.gateway import (
    EncryptedJsonEnvelope,
    GatewayApi,
    GatewayCfgDesc,
    GatewayCfgLanAuthType,
    GatewayClient,
    InteractiveAuthResult,
    InteractiveChallengeRequest,
)
from lib.http_api import HttpHeader, HttpMethod, HttpStatus
from lib.models import DutConfig, ProgressReporter, RunResult
from lib.netscan import (
    DatagramSocket,
    MdnsAnswer,
    NmapInfo,
    PortObservation,
    ResolvedHost,
    Resolver,
    ScanError,
    ScanProgress,
    ScanResult,
    check_nmap,
    find_nmap,
    new_datagram_socket,
    probe_mdns,
    resolve_host,
    run_nmap_with_progress,
    run_tcp_connect_scan,
    run_udp_scan,
    system_resolver,
)

TEST_ID: str = "ETSI EN 303 645 / ETSI TS 103 701 test case 5.6-1-2, Test Unit c"
PORTS: str = "1-65535"
NMAP_MIN_VERSION: tuple[int, int] = (7, 40)
TCP_HOST_TIMEOUT: int = 600
UDP_HOST_TIMEOUT: int = 1800
MAX_RETRIES: int = 1
TARGETED_RETRIES: int = 2
FULL_SCAN_DELAY_MS: int = 5
WIFI_MIN_DELAY_MS: float = 7.5
# Nmap truncates fractional milliseconds. Round up to preserve the requested minimum.
WIFI_SCAN_DELAY_MS: int = math.ceil(WIFI_MIN_DELAY_MS)
WIFI_TCP_HOST_TIMEOUT: int = 2700
WIFI_UDP_HOST_TIMEOUT: int = 3600
SCAN_STATS_INTERVAL: int = 30
RECHECK_ROUNDS: int = 2
RECHECK_TIMEOUT: int = 120
RECHECK_LIMIT: int = 512
MDNS_TIMEOUT: float = 3.0
TCPDUMP_START_TIMEOUT: float = 10.0
NTP_REQUEST_TIMEOUT: float = 25.0
NTP_CAPTURE_FILTER: str = "udp dst port 123 and udp[4:2] = 56 and (udp[8] & 7) = 3"
TOTAL_STEPS: int = 12  # Wrapper .env phase, ten acquisition phases, and finally-block restoration.
BENCH_STEPS: int = 6 + 2 * (TOTAL_STEPS - 1)
DEFAULT_FIELDS: tuple[str, ...] = AUTHENTICATION_DEFAULT_FIELDS + (
    "use_http", "http_url", "http_data_format", "http_auth", "use_mqtt", "mqtt_data_format", "remote_cfg_use",
    "ntp_use", "ntp_use_dhcp", "ntp_server1", "ntp_server2", "ntp_server3", "ntp_server4",
    "scan_default", "scan_coded_phy", "scan_1mbit_phy", "scan_2mbit_phy",
    "scan_channel_37", "scan_channel_38", "scan_channel_39",
)
HOTSPOT_PORTS: frozenset[int] = frozenset({53, 67, 68})
CHECKS: tuple[str, ...] = (
    "factory-default preflight", "IXIT declaration prerequisite", "documented HTTP listener", "TCP undocumented listeners",
    "TCP coverage", "UDP undocumented listeners", "hotspot servers disabled",
    "custom telemetry disabled", "NTP source identification", "documented mDNS responder",
    "UDP coverage", "NTP configuration restoration",
)
RAW_PRIVILEGE_HELP: str = (
    "The full UDP scan requires nmap with root/CAP_NET_RAW. "
    "Run sudo .venv/bin/python test_5_6_1_2_c.py."
)


@dataclass(frozen=True)
class ExpectedInterface:
    ixit_28: str
    protocol: str
    ports: tuple[int, ...]
    status: str
    role: str


EXPECTED_INTERFACES: tuple[ExpectedInterface, ...] = (
    ExpectedInterface("LogIntf-HTTP-Server", "tcp", (80,), "Enabled", "inbound"),
    ExpectedInterface("LogIntf-mDNS-Responder", "udp", (5353,), "Enabled", "inbound"),
    ExpectedInterface("LogIntf-Cloud-HTTPS-Telemetry", "tcp", (443,), "Enabled", "outbound"),
    ExpectedInterface("LogIntf-Cloud-HTTPS-Status", "tcp", (443,), "Enabled", "outbound"),
    ExpectedInterface("LogIntf-FW-Update-Client", "tcp", (443,), "Enabled", "outbound"),
    ExpectedInterface("LogIntf-Network-DNS-Client", "udp", (53,), "Enabled", "outbound"),
    ExpectedInterface("LogIntf-Network-DHCP-Client", "udp", (67, 68), "Enabled", "outbound"),
    ExpectedInterface("LogIntf-Time-NTP-Client", "udp", (123,), "Enabled", "outbound"),
    ExpectedInterface("LogIntf-Hotspot-DNS-Server", "udp", (53,), "Transient", "hotspot-only"),
    ExpectedInterface("LogIntf-Hotspot-DHCP-Server", "udp", (67, 68), "Transient", "hotspot-only"),
    ExpectedInterface("LogIntf-WiFi-WPS-Client", "802.11", (), "Transient", "management"),
    ExpectedInterface("LogIntf-Custom-HTTP-Telemetry", "tcp", (), "Disabled", "outbound"),
    ExpectedInterface("LogIntf-Custom-Stream-Telemetry", "tcp", (), "Disabled", "outbound"),
    ExpectedInterface("LogIntf-USB-UART-Log-Stream", "serial", (), "Enabled", "physical"),
    ExpectedInterface("LogIntf-USB-Boot-Flasher", "rom", (), "Enabled", "physical"),
    ExpectedInterface("LogIntf-Internal-SWD-Bus", "swd", (), "Enabled", "internal"),
)


# Reviewed authoritative summary fields: ID, type/port, protocol, access and status.
# Future IXIT changes require a reviewed model update; no new declaration is auto-allowlisted.
IXIT_SUMMARY_DECLARATIONS: tuple[tuple[str, ...], ...] = (
    ('LogIntf-HTTP-Server', 'Server / 80', 'HTTP', 'Yes (LAN / WLAN)', 'Enabled'),
    ('LogIntf-mDNS-Responder', 'Server / 5353', 'mDNS / UDP', 'Yes (LAN / WLAN)', 'Enabled'),
    ('LogIntf-Cloud-HTTPS-Telemetry', 'Client / 443', 'HTTPS', 'Yes (WAN Network)', 'Enabled'),
    ('LogIntf-Custom-HTTP-Telemetry', 'Client / Config', 'HTTP/HTTPS', 'Yes (Local Network)', 'Disabled'),
    ('LogIntf-Custom-Stream-Telemetry', 'Client / Config', 'MQTT/MQTTS/WS/WSS', 'Yes (Local Network)', 'Disabled'),
    ('LogIntf-Cloud-HTTPS-Status', 'Client / 443', 'HTTPS', 'Yes (WAN Network)', 'Enabled'),
    ('LogIntf-FW-Update-Client', 'Client / 443', 'HTTPS', 'Yes (WAN Network)', 'Enabled'),
    ('LogIntf-Time-NTP-Client', 'Client / dynamic source → server 123', 'NTP / UDP', 'Yes (WAN Network)', 'Enabled'),
    ('LogIntf-Network-DHCP-Client', 'Client / 67, 68', 'DHCP / UDP', 'Yes (Local Network)', 'Enabled'),
    ('LogIntf-Hotspot-DHCP-Server', 'Server / 67, 68', 'DHCP / UDP', 'No (Local Media Only)', 'Transient'),
    ('LogIntf-Network-DNS-Client', 'Client / 53', 'DNS / UDP', 'Yes (Local Network)', 'Enabled'),
    ('LogIntf-Hotspot-DNS-Server', 'Server / 53', 'DNS / UDP', 'No (Local Media Only)', 'Transient'),
    ('LogIntf-WiFi-WPS-Client', 'Client / Mgmt', '802.11 / WPS', 'No (Local Media Only)', 'Transient'),
    ('LogIntf-USB-UART-Log-Stream', 'Stream / Serial', 'UART / Text', 'No (Local Port Only)', 'Enabled'),
    ('LogIntf-USB-Boot-Flasher', 'Server / ROM', 'ROM Bootloader', 'No (Local Port Only)', 'Enabled'),
    ('LogIntf-Internal-SWD-Bus', 'Master-Target Link', 'SWD', 'No (Internal Only)', 'Enabled'),
)


# Pin the reviewed Description, Access and Status fields independently of the summary rows.
IXIT_DECLARATION_DIGESTS: dict[str, str] = {
    "LogIntf-HTTP-Server": "40edb4cd4dff8c03426d9be38bb123502207d9ee974bb0c9806bc6f0d057a738",
    "LogIntf-Cloud-HTTPS-Telemetry": "9b82f31ce0cee35021362906558f13f62606549fbd207484891bcab93852342e",
    "LogIntf-Custom-HTTP-Telemetry": "b146e3f5a7a87ab150df40d6a1d083503d589f6d8f312929830cb70b57ae6fe8",
    "LogIntf-Custom-Stream-Telemetry": "b7d3ada6d0ff132c2fd0dfd6b55e6ecba105b4df0654d9f28165ddd7a4644034",
    "LogIntf-Cloud-HTTPS-Status": "b4fc595d02b409f718f7d57865c3c60bbdcc37463fc6a07037aada950f4d5c20",
    "LogIntf-FW-Update-Client": "f7810b6d770abcc9281ac2068819f1afbe460ba2d5b88d6ae99ea80230f7736e",
    "LogIntf-Time-NTP-Client": "3567ab9a2d0bc17fc5d9e11ea4d6216ed12f5e48d691c0aa0ab842588dddd00d",
    "LogIntf-Network-DHCP-Client": "a80db05a263e8e000fceb65843646d8de9d601ead15aabd6421b6460b175c093",
    "LogIntf-Hotspot-DHCP-Server": "1a1db6435a3dc53a996a74a82233bfdf69c50f0c0db491ba1eb1edc53c5e73aa",
    "LogIntf-Network-DNS-Client": "b553aac6e8b522e5e3d3157d4ae286461f0c82b2807cbea2ff611b6c92d534a8",
    "LogIntf-Hotspot-DNS-Server": "4237540a8424692c617ebec81521a48f592e3004aacacb326d62b9fd2acb3302",
    "LogIntf-WiFi-WPS-Client": "cf2240da648f546bc3a616c7e4a31c00ef612ec8081bb1d5609a34b6f1d3a051",
    "LogIntf-USB-UART-Log-Stream": "cabbba57cfb83d6620b7eab7ebfa34eccc747a6f816e1443172671201734d800",
    "LogIntf-USB-Boot-Flasher": "93ca1dcf8c3b7a74a581cfbb954010827eee8c16d58e3db30d10090d5324b4b0",
    "LogIntf-Internal-SWD-Bus": "fe70c1aac65f0b5733d65a760e58842b596b1da6dfa101062d2e741f2da8460e",
    "LogIntf-mDNS-Responder": "748a0026e2b59e4056a040d0a35f1ce7bc51d7b40584c164e5782dcdae092dd4",
}


def validate_interface_declarations(directory: Path) -> None:
    """Require every reviewed IXIT declaration before using the fixed scan model."""
    text: str = (directory / "ixit_28-LogIntf.md").read_text(encoding="utf-8")
    headings: list[str] = re.findall(r"^### \*\*ID\*\*: (LogIntf-\S+)\s*$", text, re.MULTILINE)
    expected_ids: set[str] = {entry.ixit_28 for entry in EXPECTED_INTERFACES}
    if len(headings) != len(expected_ids) or set(headings) != expected_ids:
        raise InvalidSetup("IXIT documentation gap: missing, duplicate, renamed or unexpected interface declaration")
    section: re.Match[str]
    for section in re.finditer(
        r"^### \*\*ID\*\*: (LogIntf-\S+)\s*\n(.*?)(?=^### \*\*ID\*\*:|^## Summary Matrix|\Z)",
        text, re.MULTILINE | re.DOTALL,
    ):
        fields: list[str] = []
        field: str
        for field in ("Description", "Access", "Status"):
            matches: list[str] = re.findall(
                rf"^#### {field}\s*\n(.*?)(?=^#### |\Z)", section[2], re.MULTILINE | re.DOTALL,
            )
            if len(matches) != 1:
                raise InvalidSetup("IXIT documentation gap: missing or duplicate interface declaration field")
            normalized: str = " ".join(matches[0].split())
            if normalized.endswith(" ---"):
                normalized = normalized[:-4]
            fields.append(normalized)
        digest: str = hashlib.sha256("\n".join(fields).encode("utf-8")).hexdigest()
        if digest != IXIT_DECLARATION_DIGESTS[section[1]]:
            raise InvalidSetup("IXIT documentation gap: reviewed description, access or status changed")
    summary_parts: list[str] = text.split("## Summary Matrix for the Technical File\n")
    if len(summary_parts) != 2:
        raise InvalidSetup("IXIT documentation gap: missing or ambiguous authoritative summary matrix")
    rows: list[tuple[str, ...]] = []
    line: str
    for line in summary_parts[1].splitlines():
        if not line.strip().startswith("| `LogIntf-"):
            continue
        cells: tuple[str, ...] = tuple(cell.strip().strip("`") for cell in line.strip().strip("|").split("|"))
        if len(cells) != 6:
            raise InvalidSetup("IXIT documentation gap: malformed interface summary declaration")
        rows.append(cells[:5])
    if len(rows) != len(expected_ids) or set(rows) != set(IXIT_SUMMARY_DECLARATIONS):
        raise InvalidSetup("IXIT documentation gap: interface ID, role/port, protocol, access or status changed")


@dataclass(frozen=True)
class Finding:
    protocol: str
    port: int
    detail: str
    initial: str
    confirmation: str


@dataclass(frozen=True)
class NtpCaptureResult:
    source_port: int
    stdout: str
    stderr: str


class NtpCapture(Protocol):
    def start(self, dut_ip: str, host_ip: str) -> tuple[str, ...]: ...
    def collect(self, timeout: float) -> NtpCaptureResult: ...
    def stop(self) -> None: ...


def local_ipv4_for(dut_ip: str) -> str:
    route_socket: socket.socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route_socket:
        route_socket.connect((dut_ip, 123))
        return str(route_socket.getsockname()[0])


def parse_ntp_source_port(output: str, dut_ip: str, host_ip: str) -> int:
    pattern: str = rf"\b{re.escape(dut_ip)}\.(\d+) > {re.escape(host_ip)}\.123:"
    match: re.Match[str] | None = re.search(pattern, output)
    if match is None:
        raise ScanError(f"tcpdump did not report a gateway NTP request: {output.strip()}")
    port: int = int(match.group(1))
    if not 49152 <= port <= 65535:
        raise ScanError(f"tcpdump reported unexpected NTP source port {port}")
    return port


class TcpdumpNtpCapture:
    def __init__(self) -> None:
        self.process: subprocess.Popen[str] | None = None
        self.dut_ip: str = ""
        self.host_ip: str = ""
        self.startup_stderr: str = ""

    def start(self, dut_ip: str, host_ip: str) -> tuple[str, ...]:
        path: str | None = shutil.which("tcpdump")
        if path is None:
            raise ScanError("tcpdump is required for NTP source identification")
        self.dut_ip = dut_ip
        self.host_ip = host_ip
        capture_filter: str = f"src host {dut_ip} and dst host {host_ip} and {NTP_CAPTURE_FILTER}"
        command: list[str] = [path, "-i", "any", "-nn", "-l", "-c", "1", "-s", "0", capture_filter]
        process: subprocess.Popen[str] = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.process = process
        try:
            if process.stderr is None:
                raise ScanError("tcpdump stderr is unavailable")
            stderr: TextIO = cast(TextIO, process.stderr)
            deadline: float = time.monotonic() + TCPDUMP_START_TIMEOUT
            startup: bytes = b""
            while True:
                remaining: float = deadline - time.monotonic()
                if remaining <= 0 or not select.select([stderr], [], [], remaining)[0]:
                    raise ScanError("tcpdump did not become ready before the NTP configuration change")
                chunk: bytes = os.read(stderr.fileno(), 4096)
                startup += chunk
                if b"listening on" in startup:
                    self.startup_stderr = startup.decode("utf-8", errors="replace")
                    return tuple(command)
                if not chunk:
                    raise ScanError(f"tcpdump exited before listening: {startup.decode('utf-8', errors='replace')}")
        except Exception:
            self.stop()
            raise

    def collect(self, timeout: float) -> NtpCaptureResult:
        process: subprocess.Popen[str] | None = self.process
        if process is None:
            raise ScanError("tcpdump was not started")
        try:
            stdout: str
            stderr: str
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            error: subprocess.TimeoutExpired
            raise ScanError(f"No NTP client request reached the test host before timeout. Check that the DUT "
                            f"can reach {self.host_ip} on UDP/123. In a VM use bridged Ethernet.") from error
        if process.returncode != 0:
            raise ScanError(f"tcpdump exited {process.returncode}: {stderr.strip()}")
        port: int = parse_ntp_source_port(stdout, self.dut_ip, self.host_ip)
        return NtpCaptureResult(port, stdout, self.startup_stderr + stderr)

    def stop(self) -> None:
        process: subprocess.Popen[str] | None = self.process
        self.process = None
        if process is not None:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def same_public_value(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            same_public_value(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            same_public_value(actual_item, expected_item) for actual_item, expected_item in zip(actual, expected)
        )
    return actual == expected


class RecoveryEvidence(EvidenceLog):
    """Abort ordinary acquisition on reporting errors; never let them block recovery."""

    def __init__(self, log: EvidenceLog) -> None:
        self.log: EvidenceLog = log
        super().__init__(log.path, log._stream, log.started_at)
        self.recovering: bool = False
        self.failed: bool = False

    def attempt(self, operation: Callable[[], None]) -> None:
        try:
            operation()
        except Exception:  # Reporting failures are re-raised until recovery begins.
            self.failed = True
            if not self.recovering:
                raise

    def write(self, label: str, value: Any = "") -> None:
        self.attempt(lambda: self.log.write(label, value))

    def write_line(self, message: str) -> None:
        self.attempt(lambda: self.log.write_line(message))

    def write_http_request(self, request: requests.PreparedRequest) -> None:
        self.attempt(lambda: self.log.write_http_request(request))

    def write_http_response(self, response: requests.Response) -> None:
        self.attempt(lambda: self.log.write_http_response(response))

    def exception(self, error: BaseException) -> None:
        self.attempt(lambda: self.log.exception(error))

    def finish(self, verdict: str, now: Callable[[], datetime] = utc_now) -> None:
        try:
            self.attempt(lambda: self.log.finish(verdict, now))
        finally:
            self.attempt(self._stream.close)


def connected_ip(status: dict[str, Any], ssid: str | None) -> str | None:
    if not same_public_value(status.get("urc"), 0) or "ssid" not in status or status["ssid"] != ssid:
        return None
    address: Any = status.get("ip")
    if not isinstance(address, str):
        return None
    try:
        ip: ipaddress.IPv4Address = ipaddress.IPv4Address(address)
    except ValueError:
        return None
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local or address == wps_observation.HOTSPOT_IP:
        return None
    return str(ip)


def duration_text(seconds: int) -> str:
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def port_preview(ports: list[int]) -> str:
    """Keep long port lists in the evidence log."""
    if not ports:
        return ""
    limit: int = 8
    suffix: str = ", … see log" if len(ports) > limit else ""
    return f" ({', '.join(map(str, ports[:limit]))}{suffix})"


class FunctionalTest_5_6_1_2_c:
    def __init__(
        self, config: DutConfig, evidence: EvidenceLog,
        *, session_factory: Callable[[], requests.Session] = requests.Session,
        random_bytes: Callable[[int], bytes] = secrets.token_bytes,
        ecc_generate: Callable[..., ECC.EccKey] = ECC.generate,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        resolver: Resolver = system_resolver,
        socket_factory: Callable[..., DatagramSocket] = new_datagram_socket,
        find_executable: Callable[[str], str | None] = find_nmap,
        local_ip: Callable[[str], str] = local_ipv4_for,
        capture_factory: Callable[[], NtpCapture] = TcpdumpNtpCapture,
        privilege: Callable[[], bool] | None = None,
        clock: Callable[[], float] | None = None,
        ixit_directory: Path | None = None,
        progress: Callable[[str], None] | None = None,
        output: Callable[[str], None] | None = None,
        wps_settings: Path | None = None,
    ) -> None:
        self.wps_settings: Path | None = wps_settings
        self.transport: str | None = None
        self.expected_config: dict[str, Any] | None = None
        self.ixit_directory: Path = Path(__file__).resolve().parent.parent if ixit_directory is None else ixit_directory
        self.config: DutConfig = config
        self.evidence: RecoveryEvidence = evidence if isinstance(evidence, RecoveryEvidence) else RecoveryEvidence(evidence)
        self.gateway: GatewayClient
        self.gateway_factory: Callable[[DutConfig], GatewayClient] = lambda endpoint: GatewayClient(
            endpoint, self.evidence, session_factory=session_factory,
            random_bytes=random_bytes, ecc_generate=ecc_generate,
        )
        self.runner: Callable[..., subprocess.CompletedProcess[str]] | None = runner
        self.resolver: Resolver = resolver
        self.socket_factory: Callable[..., DatagramSocket] = socket_factory
        self.find_executable: Callable[[str], str | None] = find_executable
        self.local_ip: Callable[[str], str] = local_ip
        self.capture_factory: Callable[[], NtpCapture] = capture_factory
        self.privilege: Callable[[], bool] | None = privilege
        self.clock: Callable[[], float] | None = clock
        self.progress: Callable[[str], None] = progress if progress is not None else lambda message: None
        self.output: Callable[[str], None] = output if output is not None else lambda message: None
        self.outcomes: dict[str, str] = {check: "NOT RUN" for check in CHECKS}
        self.coverage_details: dict[str, str] = {}
        self.findings: list[Finding] = []
        self.factory_reset_required: bool = False
        self.mdns_confirmed: bool = False
        self.baseline_config: dict[str, Any] | None = None
        self.original_ntp_server1: str | None = None
        self.auth_session: requests.Session | None = None

    def _say(self, message: str) -> None:
        self.evidence.attempt(lambda: self.output(message))
        self.evidence.write_line(message)

    def _assert_setup(self, description: str, passed: bool, actual: Any) -> None:
        self.evidence.write("ASSERTION", AssertionEvidence(description, "PASS" if passed else "ERROR", actual))
        if not passed:
            raise InvalidSetup(description)

    def preflight_gateway(self) -> None:
        self.outcomes["factory-default preflight"] = "ERROR"
        try:
            login: InteractiveAuthResult = self.gateway.authenticate_interactive("Admin", self.config.gw_id)
        except GatewayAuthenticationModeError:
            self.factory_reset_required = True
            raise
        if login.login_response.status_code != HttpStatus.C_200_OK:
            self.factory_reset_required = True
        self._assert_setup("default Admin/gw_id login returns 200",
                           login.login_response.status_code == HttpStatus.C_200_OK,
                           login.login_response.status_code)
        auth_type: Any = login.auth_payload.get(GatewayCfgDesc.LAN_AUTH_TYPE)
        response: requests.Response = self.gateway.request(login.session, HttpMethod.GET, GatewayApi.CONFIG)
        self._assert_setup("authenticated GET /ruuvi.json returns 200",
                           response.status_code == HttpStatus.C_200_OK, response.status_code)
        payload: dict[str, Any] = self.gateway.response_json(response, GatewayApi.CONFIG, dict)
        verified_identity: bool = False
        if GatewayCfgDesc.GW_MAC in payload:
            mac: Any = payload[GatewayCfgDesc.GW_MAC]
            self._assert_setup("gw_mac is a six-octet MAC",
                               isinstance(mac, str) and OCTETS_6_RE.fullmatch(mac) is not None, mac)
            self._assert_setup("DUT gw_mac matches .env",
                               mac.replace(":", "").upper() == self.config.gw_mac.replace(":", "").upper(), mac)
            verified_identity = True
        if auth_type != GatewayCfgLanAuthType.DEFAULT and verified_identity:
            self.factory_reset_required = True
        self._assert_setup("interactive challenge reports default authentication",
                           auth_type == GatewayCfgLanAuthType.DEFAULT, auth_type)
        defaults: dict[str, Any] = default_config_values(DEFAULT_FIELDS)
        field: str
        expected: Any
        for field, expected in defaults.items():
            actual: Any = payload.get(field)
            matches: bool = field in payload and same_public_value(actual, expected)
            if not matches and verified_identity:
                self.factory_reset_required = True
            self._assert_setup(f"{field} has its public factory-default value", matches, actual)
        # Partial POSTs reset omitted MQTT fields, even when MQTT is disabled.
        self._assert_setup("verified MAC is required before partial configuration writes", verified_identity, "identity presence")
        verified_mac: str = cast(str, payload[GatewayCfgDesc.GW_MAC]).upper()
        mqtt_defaults: dict[str, str] = {
            "mqtt_prefix": f"ruuvi/{verified_mac}/",
            "mqtt_client_id": verified_mac,
        }
        for field, expected in mqtt_defaults.items():
            matches = field in payload and same_public_value(payload[field], expected)
            if not matches:
                self.factory_reset_required = True
            self._assert_setup(f"{field} matches the device-specific default before a partial POST",
                               matches, "default match" if matches else "unsafe baseline")
        second: dict[str, Any] = self._read_config(login.session)
        self._assert_setup("two stable authenticated configuration reads",
                           same_public_value(second, payload), "equal" if same_public_value(second, payload) else "different")
        self.baseline_config = payload
        self.original_ntp_server1 = payload["ntp_server1"]
        self.auth_session = login.session
        # Local evidence retains the full HTTP/configuration contract; only terminal output is secret-free.
        self.evidence.write("FULL CONFIGURATION BASELINE", payload)
        self.outcomes["factory-default preflight"] = "PASS"

    def verify_transport(self, address: str) -> None:
        if self.auth_session is None or self.baseline_config is None:
            raise InvalidSetup("Missing authenticated configuration")
        if self.expected_config is not None and not same_public_value(self.baseline_config, self.expected_config):
            raise InvalidSetup(f"{self.transport} configuration differs from the verified hotspot configuration")
        response: requests.Response = self.gateway.request(self.auth_session, HttpMethod.GET, GatewayApi.STATUS)
        if response.status_code != HttpStatus.C_200_OK:
            raise InvalidSetup(f"Authenticated GET /status.json returned {response.status_code}")
        status: dict[str, Any] = self.gateway.response_json(response, GatewayApi.STATUS, dict)
        ethernet: bool = self.transport == "Ethernet"
        ssid: str | None = None if ethernet else self.config.wifi_ssid
        if (self.baseline_config.get(GatewayCfgDesc.USE_ETH) is not ethernet
                or connected_ip(status, ssid) != address):
            raise InvalidSetup(f"Expected active {self.transport} at {address}. Check /status.json in the log.")
        self.evidence.write("VERIFIED TRANSPORT", {"interface": self.transport, "ip": address})

    def _read_config(self, session: requests.Session) -> dict[str, Any]:
        response: requests.Response = self.gateway.request(session, HttpMethod.GET, GatewayApi.CONFIG)
        if response.status_code != HttpStatus.C_200_OK:
            raise ScanError(f"authenticated GET /ruuvi.json returned {response.status_code}")
        return self.gateway.response_json(response, GatewayApi.CONFIG, dict)

    def _set_ntp_server(self, session: requests.Session, value: str) -> None:
        response: requests.Response = self.gateway.request(
            session, HttpMethod.POST, GatewayApi.CONFIG, json_body={"ntp_server1": value},
        )
        if response.status_code != HttpStatus.C_200_OK:
            raise ScanError(f"POST /ruuvi.json ntp_server1 returned {response.status_code}")

    def _verify_changed_config(self, session: requests.Session, host_ip: str) -> None:
        baseline: dict[str, Any] | None = self.baseline_config
        if baseline is None:
            raise ScanError("baseline configuration was not saved")
        actual: dict[str, Any] = self._read_config(session)
        expected: dict[str, Any] = dict(baseline)
        expected["ntp_server1"] = host_ip
        if not same_public_value(actual, expected):
            raise ScanError("NTP change read-back differs from the expected single-field configuration")
        self.evidence.write("NTP CHANGE VERIFIED", {"ntp_server1": host_ip, "other_fields_unchanged": True})

    def _restore_ntp_server(self) -> None:
        baseline: dict[str, Any] | None = self.baseline_config
        original: str | None = self.original_ntp_server1
        if baseline is None or original is None:
            raise ScanError("baseline NTP configuration was not saved")
        login: InteractiveAuthResult = self.gateway.authenticate_interactive("Admin", self.config.gw_id)
        if login.login_response.status_code != HttpStatus.C_200_OK:
            raise ScanError(f"restoration login returned {login.login_response.status_code}")
        post_error: Exception | None = None
        try:
            self._set_ntp_server(login.session, original)
        except Exception as error:  # noqa: BLE001 - Read back even if POST applied but its response was lost.
            error: Exception
            post_error = error
            self.evidence.exception(error)
        actual: dict[str, Any] = self._read_config(login.session)
        if not same_public_value(actual, baseline):
            raise ScanError("NTP restoration failed: final /ruuvi.json differs from the full baseline") from post_error
        if self.transport:
            self.auth_session = login.session
            self.verify_transport(self.gateway.config.gw_hostname)
        if post_error is not None:
            self.evidence.write("NTP RESTORATION", "POST reported an error; full GET confirms baseline")
        self.evidence.write("NTP RESTORATION", {"ntp_server1": original, "full_baseline_verified": True})

    def _scan_progress(self, protocol: str, status: ScanProgress | None, elapsed: int) -> None:
        label: str = f"{self.transport} {protocol}" if self.transport else protocol
        timing: str = f"elapsed {duration_text(elapsed)}"
        if status is None:
            self._say(f"{label} scan in progress | {timing} | waiting for Nmap ETA")
            return
        # Display only known phase names. Keep raw XML and debug output in the private log.
        phase: str = {"connect scan": "port scan", "udp scan": "port scan", "service scan": "service detection",
                      "arp ping scan": "host discovery"}.get(status.task.lower(), "Nmap task")
        estimate: str = "ETA pending"
        if status.remaining is not None:
            finish: datetime = datetime.fromtimestamp(status.timestamp + status.remaining, tz=timezone.utc).astimezone()
            estimate = f"~{duration_text(status.remaining)} left | ETA {finish:%H:%M:%S} local"
        self._say(f"{label} {phase} {status.percent:.1f}% | {timing} | {estimate}")

    def logged_runner(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.evidence.write("NMAP COMMAND", command)
        result: subprocess.CompletedProcess[str]
        try:
            if self.runner is not None:
                result = self.runner(command, **kwargs)
            elif "--stats-every" in command:
                protocol: str = "UDP" if "-sU" in command else "TCP"
                result = run_nmap_with_progress(
                    command, timeout=kwargs["timeout"], clock=self.clock or time.monotonic,
                    report=lambda status, elapsed: self._scan_progress(protocol, status, elapsed),
                )
            else:
                result = subprocess.run(command, check=kwargs.pop("check", False), **kwargs)
        except Exception as error:
            error: Exception
            self._log_raw_xml(command)
            self.evidence.exception(error)
            raise
        self.evidence.write("NMAP PROCESS", {
            "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
        })
        self._log_raw_xml(command)
        return result

    def _log_raw_xml(self, command: list[str]) -> None:
        if "-oX" not in command:
            return
        path: Path = Path(command[command.index("-oX") + 1])
        try:
            content: str = path.read_text(encoding="utf-8", errors="backslashreplace")
        except OSError:
            return
        self.evidence.write("NMAP RAW XML BEFORE PARSING", content)

    def _record_scan(self, label: str, result: ScanResult) -> None:
        self.evidence.write(f"{label} RAW NMAP XML", result.raw_xml)
        self.evidence.write(f"{label} SCAN RESULT", {
            "open": sorted(result.open_ports), "closed_count": result.closed_count,
            "filtered_count": result.filtered_count, "open_filtered_count": result.open_filtered_count,
            "closed_filtered_count": result.closed_filtered_count,
            "closed": sorted(result.closed_ports) if len(result.closed_ports) <= 256 else "see raw XML",
            "filtered": sorted(result.filtered_ports) if len(result.filtered_ports) <= 256 else "see raw XML",
            "open_filtered": sorted(result.open_filtered) if len(result.open_filtered) <= 256 else "see raw XML",
            "closed_filtered": sorted(result.closed_filtered) if len(result.closed_filtered) <= 256 else "see raw XML",
            "observations": result.observations, "elapsed_seconds": result.elapsed,
        })

    def _confirmation(self, ip: str, port: int, info: NmapInfo, protocol: str) -> ScanResult:
        kwargs: dict[str, Any] = {
            "nmap_path": info.path, "runner": self.logged_runner,
            "host_timeout": 60, "max_retries": TARGETED_RETRIES, "stats_interval": SCAN_STATS_INTERVAL,
        }
        if self.transport == "Wi-Fi":
            kwargs["scan_delay_ms"] = WIFI_SCAN_DELAY_MS
        if self.clock is not None:
            kwargs["clock"] = self.clock
        if protocol == "tcp":
            result: ScanResult = run_tcp_connect_scan(ip, f"{port:d}", **kwargs)
        else:
            result = run_udp_scan(ip, f"{port:d}", has_raw_privilege=info.has_raw_privilege, **kwargs)
        self._record_scan(f"{protocol.upper()} CONFIRMATION {port}", result)
        return result

    def _rechecks(self, ip: str, info: NmapInfo, protocol: str,
                  pending: frozenset[int]) -> Iterator[ScanResult]:
        """Recheck identified TCP ambiguities on either verified transport and UDP only on Wi-Fi."""
        if not pending or (self.transport, protocol) not in {("Ethernet", "tcp"), ("Wi-Fi", "tcp"), ("Wi-Fi", "udp")}:
            return
        prefix: str = f"{self.transport} {protocol.upper()} recheck"
        if len(pending) > RECHECK_LIMIT:
            self._say(f"{prefix} skipped. {len(pending)} unresolved ports exceed "
                      f"the limit of {RECHECK_LIMIT}. Coverage remains incomplete.")
            return
        attempt: int
        for attempt in range(1, RECHECK_ROUNDS + 1):
            label: str = f"{prefix} {attempt}/{RECHECK_ROUNDS}"
            noun: str = "port" if len(pending) == 1 else "ports"
            batch: list[int] = sorted(pending)
            ports: str = ",".join(map(str, batch))
            self._say(f"{label} for {len(batch)} unresolved {noun}{port_preview(batch)}.")
            kwargs: dict[str, Any] = {
                "nmap_path": info.path, "runner": self.logged_runner, "enumerate_ports": True,
                "scan_delay_ms": WIFI_SCAN_DELAY_MS if self.transport == "Wi-Fi" else FULL_SCAN_DELAY_MS,
                "host_timeout": RECHECK_TIMEOUT,
                "stats_interval": SCAN_STATS_INTERVAL,
                "max_retries": MAX_RETRIES,
            }
            if self.clock is not None:
                kwargs["clock"] = self.clock
            if protocol == "tcp":
                retry: ScanResult = run_tcp_connect_scan(ip, ports, **kwargs)
            else:
                retry = run_udp_scan(ip, ports, has_raw_privilege=info.has_raw_privilege,
                                     defeat_icmp_ratelimit=False, service_detection=False, **kwargs)
            self._record_scan(label, retry)
            # An ambiguous reply, even in a different state, cannot resolve the original observation.
            pending = pending - retry.closed_ports - retry.open_ports
            self.evidence.write(f"{label} REMAINING", sorted(pending))
            yield retry
            if not pending:
                break

    def _confirm_extra(self, ip: str, info: NmapInfo, protocol: str, ports: frozenset[int],
                       *, initial: str = "open") -> None:
        port: int
        for port in sorted(ports):
            confirmation: ScanResult = self._confirmation(ip, port, info, protocol)
            if port not in confirmation.open_ports:
                raise ScanError(f"unstable {protocol.upper()} finding on {port}: independent probe did not confirm open")
            hotspot: bool = protocol == "udp" and port in HOTSPOT_PORTS
            detail: str = "transient hotspot server active" if hotspot else "no enabled IXIT 28 inbound entry"
            self.findings.append(Finding(protocol, port, detail, initial, "open"))
            self.outcomes[f"{protocol.upper()} undocumented listeners"] = "FAIL"
            if protocol == "tcp":
                self.outcomes["custom telemetry disabled"] = "FAIL"
            elif hotspot:
                self.outcomes["hotspot servers disabled"] = "FAIL"

    def _compare_http(self, result: ScanResult, declared: frozenset[int]) -> None:
        http: PortObservation | None = next(
            (item for item in result.observations if item.port == 80 and item.state == "open"), None,
        )
        outcome: str
        if http is None:
            outcome = "FAIL" if 80 in result.closed_ports else "ERROR"
        elif http.service_method != "probed":
            outcome = "ERROR"
            self.coverage_details["documented HTTP listener"] = (
                f"TCP/80 is open but HTTP is unverified (method={http.service_method or 'missing'}, expected probed)."
            )
        else:
            outcome = "PASS" if 80 in declared and http.service == "http" else "FAIL"
        self.outcomes["documented HTTP listener"] = outcome
        self.evidence.write("ASSERTION", AssertionEvidence("80/tcp is open and identified as HTTP by a probe",
                                                            outcome, http))

    def _compare_tcp(self, ip: str, info: NmapInfo, result: ScanResult) -> None:
        declared: frozenset[int] = frozenset(
            port for entry in EXPECTED_INTERFACES if entry.protocol == "tcp"
            and entry.status == "Enabled" and entry.role == "inbound" for port in entry.ports
        )
        self._compare_http(result, declared)
        self.outcomes["TCP undocumented listeners"] = "ERROR"
        extra: frozenset[int] = result.open_ports - declared
        self._confirm_extra(ip, info, "tcp", extra)
        resolved: set[int] = set()
        retry: ScanResult
        for retry in self._rechecks(ip, info, "tcp", result.filtered_ports):
            if 80 in retry.closed_ports or 80 in retry.open_ports:
                self._compare_http(retry, declared)
            self._confirm_extra(ip, info, "tcp", retry.open_ports - declared, initial="filtered")
            extra |= retry.open_ports - declared
            resolved.update(retry.closed_ports, retry.open_ports)
        remaining: int = result.filtered_count - len(resolved)
        unresolved: list[int] = sorted(result.filtered_ports - resolved)
        self.evidence.write("TCP COVERAGE COMPARISON", {
            "filtered_count": result.filtered_count, "independently_resolved": sorted(resolved),
            "unresolved_filtered_count": remaining, "unresolved_filtered": unresolved,
        })
        self.outcomes["TCP undocumented listeners"] = "FAIL" if extra else "PASS"
        self.outcomes["TCP coverage"] = "ERROR" if remaining else "PASS"
        if remaining:
            noun: str = "port" if remaining == 1 else "ports"
            self.coverage_details["TCP coverage"] = (
                f"Could not resolve {remaining} filtered TCP {noun}{port_preview(unresolved)}."
            )
            if len(result.filtered_ports) < result.filtered_count:
                self.coverage_details["TCP coverage"] += " Nmap omitted individual port numbers."
        self.outcomes["custom telemetry disabled"] = "FAIL" if extra else "PASS"
        self.evidence.write("ASSERTION", AssertionEvidence("no custom telemetry or other undeclared TCP listener",
                            self.outcomes["custom telemetry disabled"], sorted(extra)))

    def _compare_udp(self, ip: str, info: NmapInfo, result: ScanResult, ntp_source_port: int) -> None:
        declared: frozenset[int] = frozenset(
            port for entry in EXPECTED_INTERFACES if entry.protocol == "udp"
            and entry.status == "Enabled" and entry.role == "inbound" for port in entry.ports
        )
        self.outcomes["UDP undocumented listeners"] = "ERROR"
        self.outcomes["hotspot servers disabled"] = "ERROR"
        extra: frozenset[int] = result.open_ports - declared
        self._confirm_extra(ip, info, "udp", extra)
        independently_resolved: set[int] = {5353} if self.mdns_confirmed else set()
        # Keep the captured source's original state for the full-scan SNTP comparison.
        ambiguous: frozenset[int] = result.filtered_ports | result.open_filtered | result.closed_filtered
        pending: frozenset[int] = ambiguous - independently_resolved - {ntp_source_port}
        retry: ScanResult
        for retry in self._rechecks(ip, info, "udp", pending):
            # A successful direct mDNS answer already excluded 5353 from this batch.
            if 5353 in retry.closed_ports:
                self.outcomes["documented mDNS responder"] = "FAIL"
                self.evidence.write("ASSERTION", AssertionEvidence(
                    "LogIntf-mDNS-Responder answers _http._tcp", "FAIL", "no answer and 5353/udp closed on recheck",
                ))
            self._confirm_extra(ip, info, "udp", retry.open_ports - declared, initial="indeterminate")
            extra |= retry.open_ports - declared
            independently_resolved.update(retry.closed_ports, retry.open_ports)
        self.outcomes["UDP undocumented listeners"] = "FAIL" if extra else "PASS"
        hotspot_states: list[tuple[int, str]] = []
        port: int
        for port in sorted(HOTSPOT_PORTS):
            if port in extra:
                hotspot_states.append((port, "open"))
                continue
            if port in result.closed_ports or port in independently_resolved:
                hotspot_states.append((port, "closed"))
                continue
            targeted: ScanResult = self._confirmation(ip, port, info, "udp")
            if port in targeted.open_ports:
                independently_resolved.add(port)
                self.findings.append(Finding("udp", port, "transient hotspot server active", "indeterminate", "open"))
                hotspot_states.append((port, "open"))
                self.outcomes["UDP undocumented listeners"] = "FAIL"
                self.outcomes["hotspot servers disabled"] = "FAIL"
            elif port in targeted.closed_ports:
                independently_resolved.add(port)
                hotspot_states.append((port, "closed"))
            else:
                hotspot_states.append((port, "indeterminate"))
        states: tuple[str, ...] = tuple(state for _, state in hotspot_states)
        self.outcomes["hotspot servers disabled"] = (
            "FAIL" if "open" in states else "ERROR" if "indeterminate" in states else "PASS"
        )
        self.evidence.write("ASSERTION", AssertionEvidence("hotspot DNS/DHCP servers on UDP 53/67/68 inactive",
                            self.outcomes["hotspot servers disabled"], hotspot_states))
        unresolved_open_filtered: frozenset[int] = result.open_filtered - independently_resolved
        unresolved_open_filtered_count: int = (
            result.open_filtered_count - len(result.open_filtered & independently_resolved)
        )
        unresolved_filtered_count: int = result.filtered_count - len(result.filtered_ports & independently_resolved)
        unresolved_closed_filtered: frozenset[int] = result.closed_filtered - independently_resolved
        unresolved_closed_filtered_count: int = (
            result.closed_filtered_count - len(result.closed_filtered & independently_resolved)
        )
        exact_sntp_only: bool = (
            unresolved_closed_filtered == frozenset({ntp_source_port})
            and unresolved_closed_filtered_count == 1
            and not unresolved_open_filtered
            and unresolved_open_filtered_count == 0
            and unresolved_filtered_count == 0
        )
        self.outcomes["UDP coverage"] = "PASS" if exact_sntp_only else "ERROR"
        comparison: dict[str, Any] = {
            "captured_sntp_source_port": ntp_source_port,
            "closed_filtered_ports": sorted(result.closed_filtered),
            "closed_filtered_count": result.closed_filtered_count,
            "open_filtered_ports": sorted(result.open_filtered),
            "open_filtered_count": result.open_filtered_count,
            "filtered_count": result.filtered_count,
            "independently_resolved": sorted(independently_resolved),
            "unresolved_closed_filtered": sorted(unresolved_closed_filtered),
            "unresolved_closed_filtered_count": unresolved_closed_filtered_count,
            "unresolved_open_filtered": sorted(unresolved_open_filtered),
            "unresolved_open_filtered_count": unresolved_open_filtered_count,
            "unresolved_filtered_count": unresolved_filtered_count,
            "only_sntp_source_is_closed_filtered": exact_sntp_only,
        }
        self.evidence.write("SNTP UDP COVERAGE COMPARISON", comparison)
        self.evidence.write("ASSERTION", AssertionEvidence(
            "captured SNTP source is the sole closed|filtered UDP port", self.outcomes["UDP coverage"], comparison,
        ))
        if not exact_sntp_only:
            listed: str = "is" if ntp_source_port in unresolved_closed_filtered else "is not"
            self.coverage_details["UDP coverage"] = (
                f"Observed {unresolved_closed_filtered_count} unresolved closed|filtered, "
                f"{unresolved_open_filtered_count} unresolved open|filtered, "
                f"{unresolved_filtered_count} unresolved filtered. "
                f"The captured SNTP source {ntp_source_port}/udp {listed} listed as closed|filtered. "
                "It must be the only unresolved port."
            )

    def _compare_mdns(self, ip: str, udp: ScanResult) -> None:
        self.outcomes["documented mDNS responder"] = "ERROR"
        self.evidence.write("MDNS REQUEST", {"ip": ip, "port": 5353,
                                              "query": "PTR _services._dns-sd._udp.local", "timeout": MDNS_TIMEOUT})
        answer: MdnsAnswer | None = probe_mdns(ip, timeout=MDNS_TIMEOUT, socket_factory=self.socket_factory)
        self.evidence.write("MDNS RESPONSE", answer if answer is not None else "no answer")
        if answer is not None:
            if 5353 not in udp.closed_ports:
                self.outcomes["documented mDNS responder"] = "PASS"
                self.mdns_confirmed = True
        elif 5353 in udp.closed_ports:
            self.outcomes["documented mDNS responder"] = "FAIL"
        self.evidence.write("ASSERTION", AssertionEvidence("LogIntf-mDNS-Responder answers _http._tcp",
                            self.outcomes["documented mDNS responder"], answer))

    def run(self) -> RunResult:
        verdict: str = "PASS"
        recovery: str | None = None
        capture: NtpCapture | None = None
        wps_verdict: str = "NOT RUN"
        wps_detail: str = "optional capture not configured" if self.wps_settings is None else "preflight incomplete"
        mutation_possible: bool = False
        try:
            self.progress("Resolving DUT LAN IPv4 address")
            resolved: ResolvedHost = resolve_host(self.config.gw_hostname, resolver=self.resolver)
            self.evidence.write("RESOLVED HOST", resolved)
            # Keep HTTP identity, writes and recovery on the exact scanned IPv4 endpoint.
            endpoint: DutConfig = replace(self.config, gw_hostname=resolved.ip)
            self.gateway = self.gateway_factory(endpoint)
            self.evidence.write("PINNED HTTP ENDPOINT", {
                "configured_hostname": self.config.gw_hostname, "base_url": endpoint.base_url,
            })
            self.progress("Checking nmap version and UDP privilege")
            info: NmapInfo = check_nmap(
                NMAP_MIN_VERSION, runner=self.logged_runner, find_executable=self.find_executable,
                **({"privilege": self.privilege} if self.privilege is not None else {}),
            )
            self.evidence.write("NMAP PREFLIGHT", info)
            if not info.has_raw_privilege:
                self.outcomes["UDP coverage"] = "ERROR"
                raise ScanError(f"{RAW_PRIVILEGE_HELP} {info.privilege_error}")
            self.progress("Authenticating and checking factory-default identity and configuration")
            self.preflight_gateway()
            if self.transport:
                self.verify_transport(resolved.ip)
            last_config_read: float = time.monotonic()
            self.outcomes["IXIT declaration prerequisite"] = "ERROR"
            validate_interface_declarations(self.ixit_directory)
            self.outcomes["IXIT declaration prerequisite"] = "PASS"
            self.evidence.write("EXPECTED IXIT 28 / IXIT 15 INTERFACE MODEL", EXPECTED_INTERFACES)
            self.evidence.write("PHYSICAL CONTEXT", "IXIT 15: Ethernet or Wi-Fi STA LAN; hotspot inactive")
            if self.wps_settings is None:
                self.evidence.write("COVERAGE LIMITATION", {
                    "interface": "LogIntf-WiFi-WPS-Client", "status": "NOT OBSERVED / OUT OF SCOPE",
                    "reason": "WPS inactivity is unverified by TCP/UDP LAN scans.",
                })
            self.progress("Scanning full TCP range and confirming unexpected listeners")
            self.outcomes["TCP coverage"] = "ERROR"
            wifi: bool = self.transport == "Wi-Fi"
            delay: int = WIFI_SCAN_DELAY_MS if wifi else FULL_SCAN_DELAY_MS
            if wifi:
                self._say(f"Wi-Fi TCP and UDP minimum delay: {WIFI_MIN_DELAY_MS:g} ms "
                          f"(Nmap uses {delay} ms between probes).")
            tcp: ScanResult = run_tcp_connect_scan(
                resolved.ip, PORTS, nmap_path=info.path, runner=self.logged_runner,
                host_timeout=WIFI_TCP_HOST_TIMEOUT if wifi else TCP_HOST_TIMEOUT,
                max_retries=MAX_RETRIES, scan_delay_ms=delay, enumerate_ports=wifi, stats_interval=SCAN_STATS_INTERVAL,
                **({"clock": self.clock} if self.clock is not None else {}),
            )
            self._record_scan("TCP", tcp)
            self._say(f"Full TCP scan completed in {duration_text(int(tcp.elapsed))}.")
            self._compare_tcp(resolved.ip, info, tcp)
            if self.wps_settings is not None:
                self._say("Observing the initialized DUT on the configured Wi-Fi monitor channel")
                try:
                    baseline: dict[str, Any] = self.baseline_config or {}
                    wps_verdict, wps_detail = wps_observation.observe_wps(
                        self.wps_settings, self.config, baseline.get("fw_ver", ""), self.evidence, last_config_read,
                        report=self._say,
                    )
                except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
                    wps_verdict, wps_detail = "ERROR", f"{type(error).__name__}: {error}"
            self.outcomes["NTP source identification"] = "ERROR"
            self.progress("Starting tcpdump for the gateway NTP client request")
            host_ip: str = self.local_ip(resolved.ip)
            self.evidence.write("LOCAL NTP CAPTURE", {
                "dut_ip": resolved.ip, "host_ip": host_ip, "filter": NTP_CAPTURE_FILTER,
            })
            active_capture: NtpCapture = self.capture_factory()
            capture = active_capture
            capture_command: tuple[str, ...] = active_capture.start(resolved.ip, host_ip)
            self.evidence.write("TCPDUMP COMMAND", capture_command)
            self.progress("Temporarily setting ntp_server1 and capturing its UDP source port")
            session: requests.Session | None = self.auth_session
            if session is None:
                raise ScanError("preflight did not retain an authenticated session")
            mutation_possible = True  # A failed or timed-out POST may still apply.
            self._set_ntp_server(session, host_ip)
            self._verify_changed_config(session, host_ip)
            ntp_capture: NtpCaptureResult = active_capture.collect(NTP_REQUEST_TIMEOUT)
            ntp_source_port: int = ntp_capture.source_port
            if not 49152 <= ntp_source_port <= 65535:
                raise ScanError(f"captured NTP source port {ntp_source_port} is outside the dynamic range")
            self.evidence.write("CAPTURED NTP CLIENT REQUEST", ntp_capture)
            self._say(f"NTP client source port: {ntp_source_port}/udp (request to {host_ip}:123)")
            self.outcomes["NTP source identification"] = "PASS"
            active_capture.stop()
            capture = None
            self.progress("Scanning full privileged UDP range")
            self.outcomes["UDP coverage"] = "ERROR"
            udp: ScanResult = run_udp_scan(
                resolved.ip, PORTS, nmap_path=info.path, runner=self.logged_runner,
                host_timeout=WIFI_UDP_HOST_TIMEOUT if wifi else UDP_HOST_TIMEOUT,
                max_retries=MAX_RETRIES, scan_delay_ms=delay, stats_interval=SCAN_STATS_INTERVAL,
                has_raw_privilege=info.has_raw_privilege, enumerate_ports=True,
                **({"clock": self.clock} if self.clock is not None else {}),
            )
            self._record_scan("UDP", udp)
            self._say(f"Full UDP scan completed in {duration_text(int(udp.elapsed))}.")
            self.progress("Probing documented mDNS responder")
            self._compare_mdns(resolved.ip, udp)
            self.progress("Confirming UDP listeners and hotspot-server disablement")
            self._compare_udp(resolved.ip, info, udp, ntp_source_port)
            self.progress("Comparing confirmed sockets with enabled IXIT 28 entries")
        except Exception as error:  # noqa: BLE001 - Preserve completed check outcomes on any acquisition error.
            error: Exception
            self.evidence.recovering = True
            self.evidence.exception(error)
            self._say(f"scan ERROR: {type(error).__name__}: {error}")
            verdict = "ERROR"
        finally:
            self.evidence.recovering = True
            if capture is not None:
                try:
                    capture.stop()
                except Exception as error:  # noqa: BLE001 - Restoration must run after capture cleanup fails.
                    error: Exception
                    self.evidence.exception(error)
                    self._say(f"tcpdump cleanup ERROR: {type(error).__name__}: {error}")
                    verdict = "ERROR"
            if mutation_possible:
                self.evidence.attempt(lambda: self.progress("Restoring and verifying the original NTP configuration"))
                self.outcomes["NTP configuration restoration"] = "ERROR"
                try:
                    self._restore_ntp_server()
                except Exception as error:  # noqa: BLE001 - Operator recovery is needed if full state differs.
                    error: Exception
                    self.evidence.exception(error)
                    self._say(f"NTP restoration ERROR: {type(error).__name__}: {error}")
                    original: str | None = self.original_ntp_server1
                    recovery = (
                        f"USER ACTION REQUIRED: Restore ntp_server1 to {original} on the verified gateway "
                        "and confirm the full GET /ruuvi.json configuration matches its pretest baseline."
                    )
                    verdict = "ERROR"
                else:
                    self.outcomes["NTP configuration restoration"] = "PASS"
        if self.evidence.failed:
            verdict = "ERROR"
        if verdict != "ERROR":
            values: tuple[str, ...] = tuple(self.outcomes.values())
            verdict = "ERROR" if "ERROR" in values or "NOT RUN" in values else (
                "FAIL" if "FAIL" in values else "PASS"
            )
        if self.factory_reset_required:
            recovery = FACTORY_RESET_MESSAGE
        finding: Finding
        for finding in self.findings:
            self.evidence.write("FINDING", finding)
            self._say(f"undocumented listener FAIL: {finding.port}/{finding.protocol} ({finding.detail})")
        check: str
        outcome: str
        for check, outcome in self.outcomes.items():
            self.evidence.write("FINAL CHECK RESULT", {"check": check, "result": outcome})
            if outcome in {"FAIL", "ERROR"}:
                detail: str = self.coverage_details.get(check, "")
                self._say(f"{check} {outcome}" + (f" — {detail}" if detail else ""))
        self.evidence.write("FINDING TABLE", self.findings)
        self.evidence.write("LAN RESULT", verdict)
        prefix: str = f"{self.transport} " if self.transport else ""
        self._say(f"{prefix}LAN verdict: {verdict}")
        self._say(f"{prefix}WPS verdict: {wps_verdict} ({wps_detail})")
        self.evidence.write("WPS RESULT", {"verdict": wps_verdict, "detail": wps_detail})
        if self.wps_settings is not None:
            self.outcomes.update({"LAN": verdict, "WPS": wps_verdict})
            if verdict == "ERROR" or wps_verdict in {"ERROR", "NOT RUN"}:
                verdict = "ERROR"
            elif wps_verdict == "FAIL":
                verdict = "FAIL"
        self.evidence.write(f"{self.transport} RESULT" if self.transport else "OVERALL RESULT", verdict)
        if self.evidence.failed:
            verdict = "ERROR"
        return RunResult(0 if verdict == "PASS" else 1 if verdict == "FAIL" else 2,
                         verdict, dict(self.outcomes), set(), recovery)


class SetupAdapter(HTTPAdapter):
    """Constrain every setup request, including the ECDH exchange, to the leased adapter."""

    def __init__(self, interface: str) -> None:
        self.interface: str = interface
        super().__init__()

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **kwargs: Any) -> None:
        kwargs["socket_options"] = [(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.interface.encode() + b"\0")]
        super().init_poolmanager(connections, maxsize, block, **kwargs)


class InitializedBench:
    def __init__(self, config: DutConfig, log: RecoveryEvidence, progress: ProgressReporter,
                 report: Callable[[str], None], make_scan: Callable[[DutConfig], FunctionalTest_5_6_1_2_c],
                 session_factory: Callable[[], requests.Session]) -> None:
        self.config: DutConfig = config
        self.log: RecoveryEvidence = log
        self.progress: ProgressReporter = progress
        self.report: Callable[[str], None] = report
        self.make_scan: Callable[[DutConfig], FunctionalTest_5_6_1_2_c] = make_scan
        self.directory: Path = Path(tempfile.mkdtemp(prefix="wps-control-", dir=log.path.parent)).resolve()
        self.radio: wps_observation.BenchRadio = wps_observation.BenchRadio(config, self.directory, log, report)
        self.baseline: dict[str, Any] = {}
        self.ethernet_address: str = ""
        self.station: str | None = None
        self.settings: Path = self.directory / "wps.json"
        self.recovery: str | None = None
        self.results: dict[str, str] = {
            "Ethernet LAN": "NOT RUN", "Ethernet WPS": "NOT RUN",
            "Wi-Fi LAN": "NOT RUN", "Wi-Fi WPS": "NOT RUN", "Ethernet recovery": "NOT RUN",
        }

        def setup_session() -> requests.Session:
            session: requests.Session = session_factory()
            session.mount("http://", SetupAdapter(self.radio.interface))
            return session

        self.hotspot: GatewayClient = GatewayClient(
            replace(config, gw_hostname=wps_observation.HOTSPOT_IP), log, session_factory=setup_session, timeout=(4, 10),
        )

    def save(self, name: str, payload: dict[str, Any]) -> None:
        def write() -> None:
            (self.directory / name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        self.log.attempt(write)

    def ethernet(self, address: str, expected: dict[str, Any] | None = None) -> dict[str, Any]:
        scan: FunctionalTest_5_6_1_2_c = self.make_scan(replace(self.config, gw_hostname=address))
        scan.transport = "Ethernet"
        scan.expected_config = expected
        scan.gateway = scan.gateway_factory(scan.config)
        try:
            scan.preflight_gateway()
            scan.verify_transport(address)
        finally:
            if scan.factory_reset_required and expected is None:
                self.recovery = FACTORY_RESET_MESSAGE
            if scan.auth_session:
                scan.auth_session.close()
        if scan.baseline_config is None:
            raise InvalidSetup("Missing Ethernet baseline")
        return scan.baseline_config

    def preflight(self) -> str:
        if not self.config.wifi_ssid or not self.config.wifi_password:
            raise InvalidSetup("Set wifi_ssid and wifi_password in .env for the dedicated 2.4 GHz lab network.")
        self.radio.check_tools()
        scan: FunctionalTest_5_6_1_2_c = self.make_scan(self.config)
        try:
            info: NmapInfo = check_nmap(
                NMAP_MIN_VERSION, runner=scan.logged_runner, find_executable=scan.find_executable,
                **({"privilege": scan.privilege} if scan.privilege is not None else {}),
            )
        except ScanError as error:
            error: ScanError
            raise InvalidSetup(f"{error}. On Ubuntu, run sudo apt update and sudo apt install nmap. "
                               "Check which version is on sudo's PATH with sudo nmap --version.") from error
        if not info.has_raw_privilege:
            raise InvalidSetup(f"{RAW_PRIVILEGE_HELP} If already running as root, check whether the Linux "
                               "environment permits raw sockets.")
        resolved: ResolvedHost = resolve_host(self.config.gw_hostname, resolver=scan.resolver)
        self.log.write("INITIAL ETHERNET RESOLUTION", resolved)
        address: str = resolved.ip
        stations: list[wps_observation.Station] = self.radio.check_host_network(address)
        self.baseline = self.ethernet(address)
        sta: Any = self.baseline.get(GatewayCfgDesc.WIFI_STA_CONFIG)
        if not isinstance(sta, dict) or sta.get(GatewayCfgDesc.SSID) not in ("", self.config.wifi_ssid):
            raise InvalidSetup("Use a dedicated Ethernet gateway with an empty or matching lab Wi-Fi SSID.")
        if (not isinstance(self.baseline.get("fw_ver"), str) or not self.baseline["fw_ver"]
                or type(self.baseline.get("eth_dhcp")) is not bool):
            raise InvalidSetup("Missing firmware version or Ethernet configuration")
        validate_interface_declarations(scan.ixit_directory)
        self.save("baseline.json", self.baseline)
        self.report(f"Radio evidence directory: {self.directory}")
        if not sta[GatewayCfgDesc.SSID]:
            self.report("First Wi-Fi connection will save the lab credentials on this gateway. "
                        "They remain saved after Ethernet is restored. Use a dedicated DUT only.")
        self.progress.step("Discovering the dedicated adapter and the lab router")
        self.radio.discover(stations)
        if not sys.stdin.isatty():
            raise InvalidSetup("Run in an interactive terminal to confirm each CONFIGURE press with Enter.")
        return address

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.radio.lease:
            raise InvalidSetup("No setup hotspot lease")
        attempt: int
        session: requests.Session
        for attempt in range(3):
            try:
                with self.hotspot.new_session() as session:
                    response: requests.Response = self.hotspot.request(session, method, path, json_body=body)
                if response.status_code != HttpStatus.C_200_OK:
                    raise InvalidSetup(f"Setup {method} {path} returned HTTP {response.status_code}")
                return self.hotspot.response_json(response, path, dict) if method == HttpMethod.GET else {}
            except GatewayConnectionError:
                if method != HttpMethod.GET or attempt == 2:
                    raise
                time.sleep(1)
        raise InvalidSetup("Missing hotspot response")

    def verify_identity(self, name: str) -> None:
        info: dict[str, Any] = self.request(HttpMethod.GET, GatewayApi.INFO)
        if (str(info.get("DEVICE_ID")).lower() != self.config.gw_id.lower()
                or str(info.get("DEVICE_ADDR")).lower() != self.config.gw_mac.lower()
                or info.get("ESP_FW") != self.baseline["fw_ver"]):
            raise InvalidSetup("Hotspot identity or firmware differs from the authenticated Ethernet DUT")
        station: str = wps_observation.mac(info["WIFI_MAC"])
        if (station in (self.radio.router.bssid, wps_observation.mac(info["ETHERNET_MAC"]), self.config.gw_mac.lower())
                or self.station not in (None, station)):
            raise InvalidSetup("Ambiguous or changed Wi-Fi station identity")
        self.station = station
        self.save(name, info)

    def configure(self, reason: str, *, uncertain: bool = False) -> None:
        prompt: str
        if uncertain:
            prompt = (">>> RETRY ETHERNET RECOVERY <<<\n"
                      "Briefly press CONFIGURE on the gateway only if you know the setup hotspot has closed.\n"
                      "If it is open or you are unsure, skip CONFIGURE.")
        else:
            prompt = (">>> PRESS CONFIGURE ON THE GATEWAY NOW <<<\n"
                      f"Briefly press and release CONFIGURE to {reason}.\n"
                      "If the setup hotspot is already open, skip CONFIGURE.")
        self.report(f"\a\n{prompt}\nKeep Ethernet connected.\n"
                    "Press Enter to confirm and start hotspot discovery. Ctrl+C cancels.")
        while True:
            reply: str = sys.stdin.readline()
            if not reply:
                raise InvalidSetup("Input closed before CONFIGURE was confirmed.")
            if reply in ("\n", "\r\n"):
                self.log.write("RECOVERY RETRY CONFIRMED" if uncertain else "CONFIGURE CONFIRMED", reason)
                return
            self.report("Press Enter without typing anything to confirm, or Ctrl+C to cancel.")

    def reconnect(self, *, recovering: bool) -> None:
        identity_file: str = "recovery-info.json" if recovering else "rejoined-info.json"
        try:
            self.radio.join(prefer_last_channel=recovering)
            try:
                self.verify_identity(identity_file)
            except GatewayConnectionError:
                if not recovering:
                    raise
                # The 60-second setup timer can expire between DHCP and GET /info.json.
                # Drop the stale lease and check all channels before asking for CONFIGURE.
                self.report("The gateway stopped responding after DHCP. Searching again for the setup hotspot.")
                self.radio.join(stop_if_closed=True)
                self.verify_identity(identity_file)
        except (wps_observation.HotspotUnavailable, GatewayConnectionError) as error:
            error: wps_observation.HotspotUnavailable | GatewayConnectionError
            if not recovering:
                raise
            if self.radio.lease:
                self.radio.leave()
            closed: bool = isinstance(error, wps_observation.HotspotClosed)
            if isinstance(error, GatewayConnectionError):
                self.report("The gateway identity check is still unreachable after reconnecting.")
            else:
                self.report(f"Could not rejoin the setup hotspot for Ethernet recovery. {error}")
            self.configure("reopen setup for Ethernet recovery", uncertain=not closed)
            self.radio.join()
            self.verify_identity(identity_file)

    def wait_connected(self, ssid: str | None) -> str:
        deadline: float = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                status: dict[str, Any] = self.request(HttpMethod.GET, GatewayApi.STATUS)
            except GatewayConnectionError:
                # A station association can move the ESP32 SoftAP onto the router's channel.
                self.reconnect(recovering=ssid is None)
                continue
            address: str | None = connected_ip(status, ssid)
            if address:
                return address
            time.sleep(1)
        raise InvalidSetup("No verified Wi-Fi connection" if ssid else "No verified Ethernet connection")

    def start_wifi(self) -> None:
        if self.baseline[GatewayCfgDesc.WIFI_STA_CONFIG][GatewayCfgDesc.SSID]:
            # Reuse an existing matching station profile without replacing its password.
            self.request(HttpMethod.POST, GatewayApi.CONNECT, {"ssid": self.config.wifi_ssid, "password": None})
            return
        exchange: InteractiveChallengeRequest = self.hotspot.prepare_interactive_challenge_request()
        with exchange.session:
            response: requests.Response = self.hotspot.send_interactive_challenge_request(exchange)
            if response.status_code != HttpStatus.C_200_OK:
                raise InvalidSetup(f"Hotspot key exchange returned HTTP {response.status_code}")
            key: bytes = self.hotspot.derive_ecdh(exchange, response).aes_key
            envelope: EncryptedJsonEnvelope = self.hotspot.build_encrypted_json(
                key, {"ssid": self.config.wifi_ssid, "password": self.config.wifi_password},
            )
            # Only the wire envelope belongs in evidence. Never log its plaintext or the setup key.
            response = self.hotspot.request(exchange.session, HttpMethod.POST, GatewayApi.CONNECT,
                                            headers={HttpHeader.RUUVI_ECDH_ENCRYPTED: "true"},
                                            json_body=envelope.json_body())
            if response.status_code != HttpStatus.C_200_OK:
                raise InvalidSetup(f"Wi-Fi provisioning returned HTTP {response.status_code}")

    def wifi_config(self, *, ethernet: bool) -> dict[str, Any]:
        return {**self.baseline, GatewayCfgDesc.USE_ETH: ethernet,
                GatewayCfgDesc.WIFI_STA_CONFIG: {GatewayCfgDesc.SSID: self.config.wifi_ssid}}

    def close_hotspot(self) -> None:
        # Only after checking the complete setup snapshot. The firmware parses even {} as a partial update.
        # No subsequent GET on the hotspot: /ruuvi.json and /status.json can restart the long timer.
        self.report("Closing the gateway setup hotspot automatically.")
        self.request(HttpMethod.POST, GatewayApi.CONFIG, {})
        self.radio.verify_closed()

    def restore(self, *, wifi: bool) -> str:
        if not self.radio.lease:
            if wifi:
                self.configure("return the gateway to Ethernet")
            self.reconnect(recovering=True)
        else:
            try:
                self.verify_identity("recovery-info.json")
            except GatewayConnectionError:
                self.reconnect(recovering=True)
        self.request(HttpMethod.DELETE, GatewayApi.CONNECT)
        try:
            current: dict[str, Any] = self.request(HttpMethod.GET, GatewayApi.CONFIG)
        except GatewayConnectionError:
            self.reconnect(recovering=True)
            current = self.request(HttpMethod.GET, GatewayApi.CONFIG)
        if current.get(GatewayCfgDesc.USE_ETH) is False:
            fields: tuple[str, ...] = ("use_eth", "eth_dhcp")
            if not self.baseline["eth_dhcp"]:
                fields += ("eth_static_ip", "eth_netmask", "eth_gw", "eth_dns1", "eth_dns2")
            self.request(HttpMethod.POST, GatewayApi.CONFIG, {k: self.baseline[k] for k in fields})
        self.request(HttpMethod.POST, GatewayApi.CONNECT, {"ssid": None, "password": None})
        address: str = self.wait_connected(None)
        restored: dict[str, Any] = self.request(HttpMethod.GET, GatewayApi.CONFIG)
        self.save("restored.json" if wifi else "after-wps.json", restored)
        if not same_public_value(restored, self.baseline):
            if not wifi or not same_public_value(restored, self.wifi_config(ethernet=True)):
                raise InvalidSetup("Unexpected public configuration change after Ethernet restoration")
            self.report("The lab station profile remains saved. All other public fields match the Ethernet baseline.")
        self.close_hotspot()
        self.ethernet(address, restored)
        self.report(f"Verified authenticated Ethernet recovery at {address}.")
        return address

    @contextmanager
    def setup(self, *, wifi: bool) -> Iterator[None]:
        if wifi and not self.baseline[GatewayCfgDesc.WIFI_STA_CONFIG][GatewayCfgDesc.SSID]:
            self.report("This step saves the lab Wi-Fi credentials on the gateway. "
                        "Cancel before pressing CONFIGURE if the profile must remain empty.")
        self.configure("connect to lab Wi-Fi" if wifi else "collect the DUT WPS positive control")
        self.results["Ethernet recovery"] = "ERROR"
        try:
            self.radio.join()
            self.verify_identity("wifi-info.json" if wifi else "dut-info.json")
        except (Exception, KeyboardInterrupt):
            if not self.radio.association_attempted:
                self.results["Ethernet recovery"] = "NOT RUN"
                self.recovery = ("USER ACTION REQUIRED: No hotspot connection was attempted. "
                                 "Check Ethernet and wait for the gateway setup hotspot to close before retrying.")
                raise
            # Associating alone can suspend Ethernet. Never write to an unidentified hotspot.
            self.recovery = ("USER ACTION REQUIRED: Setup identity unverified. Check Ethernet on the intended "
                             "gateway and close its configuration hotspot before retrying.")
            raise
        try:
            if not same_public_value(self.request(HttpMethod.GET, GatewayApi.CONFIG), self.baseline):
                raise InvalidSetup("Hotspot configuration differs from the authenticated baseline")
            yield
        finally:
            self.log.recovering = True
            try:
                if wifi:
                    self.log.attempt(lambda: self.progress.step("Restoring and verifying Ethernet"))
                self.ethernet_address = self.restore(wifi=wifi)
                self.results["Ethernet recovery"] = "PASS"
            except (Exception, KeyboardInterrupt):
                self.recovery = (self.recovery or "") + (
                    " USER ACTION REQUIRED: Ethernet recovery unverified. Open the verified gateway's "
                    "setup hotspot, cancel WPS, select Ethernet and compare with baseline.json."
                )
                raise
            finally:
                self.log.recovering = False
        if self.log.failed:
            raise InvalidSetup("Evidence recording failed during recovery")

    def wait_idle(self) -> None:
        self.report("WPS pairing is active on the router. Waiting for it to expire automatically.")
        deadline: float = time.monotonic() + 190
        consecutive: int = 0
        while time.monotonic() < deadline:
            consecutive = consecutive + 1 if self.radio.router_state() == "idle" else 0
            if consecutive == 2:
                return
        raise InvalidSetup("Could not verify two consecutive idle router samples")

    def verify_router_idle(self) -> None:
        self.radio.monitor()
        self.report("Checking reference beacons. Do not activate WPS on the router during this test.")
        sample: int
        for sample in range(15):
            state: str = self.radio.router_state()
            if state == "idle":
                break
            if state == "pbc":
                self.wait_idle()
                break
            if sample == 4:
                self.report("Still waiting for usable reference beacons.")
        else:
            raise InvalidSetup("No usable router beacons. Check reception, BSSID and channel.")

    def refresh_wps_timer(self) -> None:
        """Refresh the setup timer while the single radio still has a verified hotspot route."""
        if not self.radio.lease:
            raise InvalidSetup("Missing verified setup connection for the WPS control")
        # A busy WPS radio may already be off channel. Do not spend the capture window on GET retries.
        client: GatewayClient = GatewayClient(self.hotspot.config, self.log,
                                              session_factory=self.hotspot.session_factory, timeout=(2, 2))
        session: requests.Session
        try:
            with client.new_session() as session:
                response: requests.Response = client.request(session, HttpMethod.GET, GatewayApi.CONFIG)
        except GatewayConnectionError as error:
            error: GatewayConnectionError
            self.log.write("WPS TIMER REFRESH ERROR", str(error))
            self.report("Could not confirm the setup timer refresh. Starting the WPS capture immediately.")
            return
        if response.status_code != HttpStatus.C_200_OK:
            raise InvalidSetup(f"WPS timer refresh returned HTTP {response.status_code}")
        current: dict[str, Any] = client.response_json(response, GatewayApi.CONFIG, dict)
        if not same_public_value(current, self.baseline):
            raise InvalidSetup("Gateway configuration changed while starting WPS")
        self.report("Refreshed the 60-second setup timer before switching to monitor mode.")

    def collect_control(self) -> None:
        router: wps_observation.AccessPoint = self.radio.router
        self.verify_router_idle()
        with self.setup(wifi=False):
            if self.station is None:
                raise InvalidSetup("Missing verified Wi-Fi station for the WPS control")
            self.report("Starting WPS on the gateway automatically. No action needed.")
            self.request(HttpMethod.POST, GatewayApi.CONNECT_WPS, {})
            self.refresh_wps_timer()
            # monitor() releases the hotspot lease. Timer refreshes cannot run during this capture.
            self.radio.monitor()
            self.radio.record_control(self.station)
        self.save("wps.json", {"monitor": wps_observation.MONITOR, "frequency_mhz": router.frequency,
                               "reference_bssid": router.bssid, "dut_info": "dut-info.json",
                               "positive_control": "wps-active.pcapng"})
        control: tuple[str, str, str, int] = wps_observation.validate_control(
            self.settings, self.config, self.baseline["fw_ver"], self.log,
        )
        if control != (self.station, router.bssid, wps_observation.MONITOR, router.frequency):
            raise InvalidSetup("Positive control differs from the verified station, monitor, router or channel")
        self.report(f"Verified fresh DUT positive control: {self.settings}")

    def scan(self, transport: str, address: str, expected: dict[str, Any]) -> bool:
        self.results[f"{transport} WPS"] = "ERROR"
        self.radio.monitor()
        self.results[f"{transport} WPS"] = "NOT RUN"
        self.results[f"{transport} LAN"] = "ERROR"
        self.report(f"Starting initialized {transport} checks at {address}. Wait for the next CONFIGURE prompt.")
        scan: FunctionalTest_5_6_1_2_c = self.make_scan(replace(self.config, gw_hostname=address))
        scan.transport = transport
        scan.expected_config = expected
        scan.wps_settings = self.settings
        result: RunResult = scan.run()
        self.log.recovering = False
        self.results.update({f"{transport} {name}": value for name, value in result.outcomes.items()})
        if result.recovery_message:
            self.recovery = result.recovery_message
        return result.outcomes["LAN"] != "ERROR" and not self.log.failed

    def run_wifi(self) -> None:
        self.progress.step("Switching the verified gateway to the lab Wi-Fi network")
        with self.setup(wifi=True):
            self.start_wifi()
            # Do not rely on the old association, address, or the default channel.
            self.reconnect(recovering=False)
            address: str = self.wait_connected(self.config.wifi_ssid)
            if self.radio.last_hotspot_frequency != self.radio.router.frequency:
                raise InvalidSetup("The connected gateway is on a different channel from the lab reference AP.")
            expected: dict[str, Any] = self.wifi_config(ethernet=False)
            if not same_public_value(self.request(HttpMethod.GET, GatewayApi.CONFIG), expected):
                raise InvalidSetup("Wi-Fi configuration differs from the expected station and transport change")
            self.save("wifi-baseline.json", expected)
            self.close_hotspot()
            self.scan("Wi-Fi", address, expected)

    def run(self) -> RunResult:
        failed: bool = False
        try:
            self.progress.step("Checking Linux tools, networking and the initialized Ethernet DUT")
            self.ethernet_address = self.preflight()
            self.progress.step("Collecting a fresh gateway WPS positive control")
            self.results["WPS positive control"] = "ERROR"
            with self.radio.dedicated():
                try:
                    self.radio.verify_closed()
                    self.collect_control()
                    self.results["WPS positive control"] = "PASS"
                    if self.scan("Ethernet", self.ethernet_address, self.baseline):
                        self.run_wifi()
                    else:
                        self.report("Skipping Wi-Fi because the Ethernet LAN checks or evidence recording "
                                    "were incomplete. The combined WPS verdict requires both transports.")
                finally:
                    self.log.recovering = True
        except (Exception, KeyboardInterrupt) as error:
            error: Exception | KeyboardInterrupt
            self.log.recovering = True
            failed = True
            self.log.exception(error)  # noqa: TRY401 - EvidenceLog requires the exception object.
            self.report(f"Bench ERROR: {type(error).__name__}: {error}")
        self.log.recovering = True
        verdicts: list[str] = list(self.results.values())
        component: str
        for component in ("LAN", "WPS"):
            values: tuple[str, str] = (self.results[f"Ethernet {component}"], self.results[f"Wi-Fi {component}"])
            combined: str = ("NOT RUN" if values == ("NOT RUN", "NOT RUN") else
                             "ERROR" if "ERROR" in values or "NOT RUN" in values else
                             "FAIL" if "FAIL" in values else "PASS")
            if component == "WPS" and self.results.get("WPS positive control") == "ERROR":
                combined = "ERROR"
            self.results[component] = combined
            self.report(f"{component} verdict: {combined} (Ethernet: {values[0]}, Wi-Fi: {values[1]})")
        self.report(f"Ethernet recovery: {self.results['Ethernet recovery']}")
        self.log.write("BENCH RESULTS", self.results)
        verdict: str = ("ERROR" if failed or self.log.failed or "ERROR" in verdicts or "NOT RUN" in verdicts else
                        "FAIL" if "FAIL" in verdicts else "PASS")
        self.log.write("OVERALL RESULT", verdict)
        return RunResult(0 if verdict == "PASS" else 1 if verdict == "FAIL" else 2,
                         verdict, self.results, set(), self.recovery)


def execute_test_5_6_1_2_c(
    work_dir: Path | None = None,
    *, session_factory: Callable[[], requests.Session] = requests.Session,
    random_bytes: Callable[[int], bytes] = secrets.token_bytes,
    ecc_generate: Callable[..., ECC.EccKey] = ECC.generate,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    resolver: Resolver = system_resolver,
    socket_factory: Callable[..., DatagramSocket] = new_datagram_socket,
    find_executable: Callable[[str], str | None] = find_nmap,
    local_ip: Callable[[str], str] = local_ipv4_for,
    capture_factory: Callable[[], NtpCapture] = TcpdumpNtpCapture,
    privilege: Callable[[], bool] | None = None,
    clock: Callable[[], float] | None = None,
    ixit_directory: Path | None = None,
    now: Callable[[], datetime] = utc_now,
    output: Callable[[str], None] = print,
) -> RunResult:
    directory: Path = Path.cwd() if work_dir is None else work_dir
    result: RunResult = RunResult(2, "ERROR", {check: "NOT RUN" for check in CHECKS}, set())
    try:
        log: RecoveryEvidence = RecoveryEvidence(EvidenceLog.create(directory / "logs", "test_5_6_1_2_c", now))
    except Exception:  # noqa: BLE001 - No DUT activity is permitted without an evidence file.
        try:
            output("setup ERROR: could not create evidence log")
        except Exception:  # noqa: BLE001, S110 - Both reporting channels are unavailable; return setup ERROR.
            pass
        return result

    def report(message: str) -> None:
        log.attempt(lambda: output(message))
        log.write_line(message)

    progress: ProgressReporter = ProgressReporter(report, BENCH_STEPS)
    try:
        log.attempt(lambda: output(f"Open log file: {log.path}"))
        log.write("TEST CASE AND UNIT", TEST_ID)
        log.write("UTC START", format_utc(log.started_at))
        log.write("PRECONDITIONS", (
            "Dedicated initialized gateway on same LAN segment, SoftAP inactive; nmap >= 7.40, "
            "root/CAP_NET_RAW for UDP, tcpdump for outbound NTP capture, "
            "host mDNS resolution or IPv4 gw_hostname; ntp_server1 is temporarily changed and restored"
        ))
        progress.step("Loading and validating .env")
        config: DutConfig = load_dut_config(directory / ".env")
        log.write("DUT CONFIGURATION", config)

        def make_scan(endpoint: DutConfig) -> FunctionalTest_5_6_1_2_c:
            return FunctionalTest_5_6_1_2_c(
                endpoint, log, session_factory=session_factory, random_bytes=random_bytes,
                ecc_generate=ecc_generate, runner=runner, resolver=resolver,
                socket_factory=socket_factory, find_executable=find_executable,
                local_ip=local_ip, capture_factory=capture_factory,
                privilege=privilege, clock=clock, ixit_directory=ixit_directory, progress=progress.step, output=output,
            )

        result = InitializedBench(config, log, progress, report, make_scan, session_factory).run()
    except Exception as error:
        error: Exception
        log.recovering = True
        log.exception(error)  # noqa: TRY401 - EvidenceLog needs the exception object.
        report(f"setup ERROR: {type(error).__name__}" + (f": {error}" if isinstance(error, InvalidSetup) else ""))
        result.outcomes.update({"LAN": "ERROR", "WPS": "NOT RUN"})
        report("LAN verdict: ERROR")
        report("WPS verdict: NOT RUN (preflight incomplete)")
    finally:
        log.recovering = True
        if result.recovery_message is not None:
            log.write("USER ACTION REQUIRED", result.recovery_message)
            log.attempt(lambda: output(result.recovery_message or ""))
        if log.failed:
            result = replace(result, verdict="ERROR", exit_code=2)
        log.attempt(lambda: output(f"Overall verdict: {result.verdict}"))
        if log.failed:
            result = replace(result, verdict="ERROR", exit_code=2)
        log.finish(result.verdict, now)
        if log.failed:
            result = replace(result, verdict="ERROR", exit_code=2)
            log.attempt(lambda: output(f"Overall verdict: {result.verdict}"))
    return result


def interrupt_bench(_signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def main() -> int:
    if sys.platform != "linux":
        print("This live test requires Linux. Use an Ubuntu VM with bridged Ethernet and USB Wi-Fi passthrough.")
        return 2
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        print("The dedicated Wi-Fi adapter, packet capture and UDP checks require root on Linux. "
              "Run: sudo .venv/bin/python test_5_6_1_2_c.py")
        return 2
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt_bench)
    signal.signal(signal.SIGHUP, interrupt_bench)
    return execute_test_5_6_1_2_c(output=lambda message: print(message, flush=True)).exit_code


if __name__ == "__main__":
    sys.exit(main())
