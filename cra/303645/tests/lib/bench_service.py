"""Unprivileged Linux client for the fixed Ruuvi bench socket protocol."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import struct
import subprocess
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterator, Mapping

import requests
from requests.adapters import HTTPAdapter

from .config import OCTETS_6_RE
from .errors import InvalidSetup
from .evidence import EvidenceLog
from .models import DutConfig
from .netscan import NtpCaptureResult, ResolveRecords, ScanProgress, parse_progress_tail, system_resolver

BENCH_SOCKET: str = "/run/ruuvi-bench.sock"
BENCH_VERSION: int = 3
MAX_EVIDENCE_RECORD: int = 64 * 1024
ASSESSMENT_VERSION: int = 7
LAN_VERSION: int = 6
INSTALL: str = (
    "From integration_tests/ run sudo ./ruuvi-bench-service install to install or update the service. "
    "Sign out and back in after group changes."
)
LAN_INSTALL: str = INSTALL + " For a bench without a spare Wi-Fi adapter use install --lan-only."
SETUP_IP: str = "10.10.0.1"
SETUP_NETWORK: ipaddress.IPv4Network = ipaddress.IPv4Network("10.10.0.0/24")
INTERFACE: re.Pattern[str] = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}")


class ScanInterrupted(InvalidSetup):
    """The service can retry this scan, but it establishes neither presence nor absence."""


class AssociationFailed(InvalidSetup):
    """The service restored the station after a failed join. Check the LAN route before retrying."""


class AdapterChanged(InvalidSetup):
    """The original station is missing or has been replaced."""


class RadioCleanupError(InvalidSetup):
    """The radio restoration or the independent LAN route check failed."""

    def __init__(self, *args: str, route_verified: bool = False) -> None:
        super().__init__(*args)
        self.route_verified: bool = route_verified


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = dict(pairs)
    if len(fields) != len(pairs):
        raise InvalidSetup("duplicate JSON field")
    return fields


class BenchClient:
    def __init__(self, channel: socket.socket) -> None:
        self.channel: socket.socket = channel
        self.terminal_error: InvalidSetup | KeyboardInterrupt | None = None
        self.radio_assessment: bool = False
        self.radio_restored: bool | None = None

    @contextmanager
    def _transfer(self) -> Iterator[None]:
        if self.terminal_error is not None:
            raise InvalidSetup("Bench service session already ended")
        # Only a reply to this transfer can establish restoration. Unread evidence
        # or a pending reply could otherwise be mistaken for a close acknowledgement.
        self.radio_restored = None
        try:
            yield
        except ScanInterrupted:
            raise  # The service explicitly permits a fresh scan on this session.
        except InvalidSetup as failure:
            failure: InvalidSetup
            self.terminal_error = failure
            raise
        except KeyboardInterrupt as interrupt:
            interrupt: KeyboardInterrupt
            self.terminal_error = interrupt
            self.radio_restored = None
            raise

    def request(self, operation: str, **fields: str | int) -> Any:
        packet: bytes = json.dumps({"op": operation, **fields}, allow_nan=False).encode("ascii")
        if len(packet) > (4096 if operation == "udp" else 1024):
            raise InvalidSetup("oversized bench service request")
        return self._exchange(operation, packet)

    def receive(self, operation: str) -> Any:
        return self._exchange(operation, None)

    def _exchange(self, operation: str, packet: bytes | None) -> Any:
        with self._transfer():
            try:
                if packet is not None and self.channel.send(packet) != len(packet):
                    raise InvalidSetup("incomplete bench service request")
                reply: bytes = self.channel.recv(1025)
                return self._decode_reply(operation, reply)
            except OSError as error:
                error: OSError
                raise InvalidSetup(
                    f"Bench service I/O failed during {operation} ({type(error).__name__}). "
                    "Check journalctl -u 'ruuvi-bench@*.service' for a timeout or restart."
                ) from error

    def _decode_reply(self, operation: str, reply: bytes) -> Any:
        if not reply or len(reply) > 1024:
            raise InvalidSetup("bench service disconnected or sent an oversized response")
        try:
            response: Any = json.loads(reply, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError) as invalid:
            invalid: ValueError | RecursionError
            raise InvalidSetup(f"Invalid bench service JSON during {operation}") from invalid
        if not isinstance(response, dict):
            raise InvalidSetup("invalid bench service response")
        if "error" in response:
            detail: Any = response["error"]
            if not isinstance(detail, str) or not detail.strip():
                raise InvalidSetup("Invalid bench service error")
            if self.radio_assessment and set(response) == {"error", "restored"}:
                if type(response["restored"]) is not bool:
                    raise InvalidSetup("Invalid radio restoration reply")
                self.radio_restored = response["restored"]
            elif set(response) != {"error"}:
                raise InvalidSetup("invalid bench service response")
            rejected: bool = operation == "join" and detail == "association not verified"
            # The v3 worker sends a rejection only after cleanup. A cleanup failure
            # replaces that rejection with this dedicated error. V7 requires explicit proof.
            if not self.radio_assessment and operation == "reserve":
                self.radio_restored = detail.strip() != "bench service could not verify radio restoration"
            elif rejected and not self.radio_assessment:
                self.radio_restored = True
            if rejected and self.radio_restored is True:
                raise AssociationFailed("bench service: association not verified")
            raise InvalidSetup(f"bench service: {detail}")
        if operation == "scan" and set(response) == {"scan_error"} and isinstance(response["scan_error"], str):
            raise ScanInterrupted(response["scan_error"])
        if set(response) != {"ok"}:
            raise InvalidSetup("invalid bench service response")
        return response["ok"]

    def read_block(self, size: int, limit: int, *, single_record: bool = False) -> bytes:
        """Read a counted block. A DHCP capture must fit in one nonempty packet."""
        data: bytearray = bytearray()
        with self._transfer():
            minimum: int = 1 if single_record else 0
            if type(size) is not int or not minimum <= size <= limit:
                raise InvalidSetup("Invalid bench evidence size")
            try:
                while len(data) < size:
                    # DHCP uses one record of up to 64 KiB. Assessments can send smaller chunks.
                    count: int = min(MAX_EVIDENCE_RECORD, size - len(data))
                    chunk: bytes = self.channel.recv(count + 1)
                    if not chunk or len(chunk) > count or (single_record and len(chunk) != size):
                        raise InvalidSetup("Invalid or incomplete bench evidence")
                    data.extend(chunk)
            except OSError as error:
                error: OSError
                raise InvalidSetup("Bench evidence transfer interrupted") from error
        return bytes(data)

    def confirm(self, operation: str) -> None:
        if self.request(operation) is not True:
            raise InvalidSetup(f"bench service did not confirm {operation}")


@contextmanager
def bench_connection(
    *, dhcp: bool = False, assessment: str | None = None, lan_only: bool = False,
) -> Iterator[BenchClient]:
    """Authenticate the peer and protocol before sending any bench settings."""
    if not hasattr(socket, "SO_PEERCRED") or not hasattr(socket, "SOCK_SEQPACKET"):
        raise InvalidSetup("The ruuvi-bench service requires Linux")
    hint: str = INSTALL + (" For a bench without a spare Wi-Fi adapter use install --dhcp-only." if dhcp else "")
    if lan_only:
        hint = LAN_INSTALL
    channel: socket.socket
    error: OSError
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
        channel.settimeout(5)
        try:
            channel.connect(BENCH_SOCKET)
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise InvalidSetup(f"ruuvi-bench.socket is missing or inactive. {hint}") from error
        except PermissionError as error:
            raise InvalidSetup(
                f"Permission denied for {BENCH_SOCKET}. Check ruuvi-bench membership with id -nG. "
                "Sign out and back in after group changes or ask an administrator to check socket permissions."
            ) from error
        except OSError as error:
            raise InvalidSetup("Cannot connect to ruuvi-bench.socket. Check systemctl status ruuvi-bench.socket") from error
        credentials: bytes = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        if struct.unpack("iII", credentials)[1] != 0:
            raise InvalidSetup("bench service peer is not root")
        channel.settimeout(25 if dhcp else 75)
        client: BenchClient = BenchClient(channel)
        version: Any = client.request("hello")
        if type(version) is not int or version != BENCH_VERSION:
            raise InvalidSetup(f"incompatible bench service version. {hint}")
        if assessment is not None:
            try:
                version = client.request("lan_assessment" if lan_only else "assessment", gw_mac=assessment.upper())
            except InvalidSetup as problem:
                problem: InvalidSetup
                raise InvalidSetup(f"Assessment service unavailable ({problem}). {hint}") from problem
            if type(version) is not int or version != (LAN_VERSION if lan_only else ASSESSMENT_VERSION):
                raise InvalidSetup(f"Incompatible assessment service. {hint}")
            client.radio_assessment = not lan_only
            channel.settimeout(165)  # The longest uninterrupted capture is 120 seconds plus startup and cleanup.
        yield client


def _lan_neighbor(mac: Any, gateway: str) -> str:
    if (not isinstance(mac, str) or not OCTETS_6_RE.fullmatch(mac) or mac.upper() == gateway.upper()
            or not int(mac.replace(":", ""), 16) or int(mac[:2], 16) & 1):
        raise InvalidSetup("Invalid Gateway LAN neighbor")
    return mac.lower()


class ServiceDhcpCapture:
    """One service-owned capture. Only the runner decides when to stop and interpret it."""

    def __init__(self, client: BenchClient, address: str, interface: str, ethernet_mac: str) -> None:
        self._client: BenchClient | None = client
        self.address: str = address
        self.interface: str = interface
        self.ethernet_mac: str = ethernet_mac

    @classmethod
    @contextmanager
    def open(cls, *, hostname: str, gw_mac: str) -> Iterator[ServiceDhcpCapture]:
        """Yield only after verified readiness. Disconnecting aborts an unfinished capture."""
        if not isinstance(gw_mac, str) or not OCTETS_6_RE.fullmatch(gw_mac) or not int(gw_mac.replace(":", ""), 16):
            raise InvalidSetup("Invalid Gateway identity MAC")
        client: BenchClient
        with bench_connection(dhcp=True) as client:
            address: str = _lan_address(hostname)
            ready: Any = client.request("dhcp_start", gw_mac=gw_mac.upper(), ipv4=address)
            if not isinstance(ready, dict) or set(ready) != {"interface", "ethernet_mac"}:
                raise InvalidSetup("Bench service did not confirm DHCP capture readiness")
            interface: Any = ready["interface"]
            if not isinstance(interface, str) or not INTERFACE.fullmatch(interface) or interface in ("any", "lo"):
                raise InvalidSetup("Invalid DHCP capture interface")
            capture: ServiceDhcpCapture = cls(client, address, interface, _lan_neighbor(ready["ethernet_mac"], gw_mac))
            try:
                yield capture
            finally:
                capture._client = None

    def stop(self) -> bytes:
        """Stop exactly once and return the complete, bounded binary record."""
        client: BenchClient | None = self._client
        if client is None:
            raise InvalidSetup("No active bench DHCP capture")
        # A lost reply must never cause a second stop or a read from the wrong record.
        self._client = None
        size: Any = client.request("dhcp_stop")
        return client.read_block(size, MAX_EVIDENCE_RECORD, single_record=True)


@dataclass(frozen=True)
class BenchLan:
    """Use a fresh, policy-bound connection for each privileged LAN operation."""

    gateway: str
    lan_only: bool

    def connection(self) -> ContextManager[BenchClient]:
        return bench_connection(assessment=self.gateway, lan_only=self.lan_only)

    def tools(self) -> str:
        client: BenchClient
        with self.connection() as client:
            version: Any = client.request("tools")
            if not isinstance(version, str) or not re.fullmatch(r"Nmap version \d+\.\d+", version):
                raise InvalidSetup("Assessment tools unavailable")
            return version

    def target(self, address: str) -> str:
        """Pin the installed on-link neighbor after the runner has authenticated the Gateway."""
        client: BenchClient
        with self.connection() as client:
            mac: Any = client.request("target", ipv4=address)
        return _lan_neighbor(mac, self.gateway)

    def udp(
        self, command: list[str], transport: str | None, link_mac: str | None, evidence: EvidenceLog,
        report: Callable[[ScanProgress | None, int], None],
    ) -> subprocess.CompletedProcess[str]:
        """Translate only the runner's UDP profiles. No executable, flags or output path cross the socket."""
        path: str = command[command.index("-oX") + 1]
        fields: dict[str, str] = {"phase": "probe"}
        if path != "-":
            if not link_mac or transport not in ("Ethernet", "Wi-Fi"):
                raise InvalidSetup("Missing verified Gateway link identity")
            ports: str = command[command.index("-p") + 1]
            fields = {"ipv4": command[-1], "link_mac": link_mac, "transport": transport, "phase": "full"}
            if ports != "1-65535":
                fields.update(phase="confirmation" if "-sV" in command else "recheck", ports=ports)
        client: BenchClient
        with self.connection() as client:
            evidence.write("SERVICE UDP PROFILE", fields)
            result: Any = client.request("udp", **fields)
            last: int = 0
            previous: ScanProgress | None = None
            while isinstance(result, dict) and set(result) == {"elapsed", "tail"}:
                elapsed: int = result["elapsed"]
                if type(elapsed) is not int or not 0 <= elapsed <= 3630:
                    raise InvalidSetup("Invalid UDP progress")
                status: ScanProgress | None = parse_progress_tail(client.read_block(result["tail"], 8192))
                if status is not None and status != previous:
                    report(status, elapsed)
                    last, previous = elapsed, status
                elif elapsed - last >= 45:
                    report(None, elapsed)
                    last = elapsed
                result = client.receive("udp")
            if (not isinstance(result, dict) or set(result) != {"code", "sizes"} or type(result["code"]) is not int
                    or not isinstance(result["sizes"], list) or len(result["sizes"]) != 3):
                raise InvalidSetup("Invalid UDP acquisition response")
            sizes: list[int] = result["sizes"]
            xml: bytes = client.read_block(sizes[0], 64 * 1024 * 1024)
            if path != "-":
                Path(path).write_bytes(xml)
            stdout: str = client.read_block(sizes[1], 512 * 1024 * 1024).decode("utf-8")
            stderr: str = client.read_block(sizes[2], 512 * 1024 * 1024).decode("utf-8")
            return subprocess.CompletedProcess(command, result["code"], stdout, stderr)


class ServiceNtpCapture:
    """Keep the readiness handshake ahead of the first configuration write."""

    def __init__(self, lan: BenchLan, link_mac: str, parse_port: Callable[[str, str, str], int]) -> None:
        self.lan: BenchLan = lan
        self.parse_port: Callable[[str, str, str], int] = parse_port
        self.link_mac: str = link_mac
        self.stack: ExitStack = ExitStack()
        self.client: BenchClient | None = None
        self.dut_ip: str = ""
        self.host_ip: str = ""

    def start(self, dut_ip: str, host_ip: str) -> tuple[str, ...]:
        self.dut_ip = dut_ip
        self.host_ip = host_ip
        client: BenchClient = self.stack.enter_context(self.lan.connection())
        self.client = client
        result: Any = client.request("ntp", ipv4=dut_ip, host=host_ip, link_mac=self.link_mac)
        if (not isinstance(result, dict) or result.get("ready") is not True
                or not isinstance(result.get("command"), list) or not result["command"]
                or not all(isinstance(arg, str) for arg in result["command"]) or result["command"][0] != "tcpdump"):
            raise InvalidSetup("Bench service did not confirm NTP capture readiness")
        return tuple(result["command"])

    def collect(self, timeout: float) -> NtpCaptureResult:
        if not self.client or timeout != 25.0:
            raise InvalidSetup("No active bench NTP capture or unexpected deadline")
        reply: Any = self.client.request("collect")
        if not isinstance(reply, list) or len(reply) != 2 or not all(isinstance(line, str) for line in reply):
            raise InvalidSetup("Invalid NTP capture response")
        return NtpCaptureResult(self.parse_port(reply[0], self.dut_ip, self.host_ip), reply[0], reply[1])

    def stop(self) -> None:
        self.client = None
        self.stack.close()


def saved_adapter(path: Path) -> str:
    """Read only the adapter selection. Keep integration credentials out of errors and evidence."""
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    except (OSError, ValueError, InvalidSetup) as error:
        error: OSError | ValueError | InvalidSetup
        raise InvalidSetup(f"Cannot read {path} for wifi_adapter. {INSTALL}") from error
    name: Any = data.get("wifi_adapter") if isinstance(data, dict) else None
    if not isinstance(name, str) or not INTERFACE.fullmatch(name) or name in ("lo", "any"):
        raise InvalidSetup(f"Missing or invalid top-level wifi_adapter in {path}. {INSTALL}")
    return name


@dataclass(frozen=True)
class Route:
    interface: str
    source: str
    gateway: str | None = None
    table: str | int = "main"


def _adapter_index(adapter: str) -> int:
    try:
        index: int = socket.if_nametoindex(adapter)
    except (AttributeError, OSError) as error:
        error: AttributeError | OSError
        raise AdapterChanged("Cannot verify the dedicated USB adapter") from error
    if index <= 0:
        raise AdapterChanged("Invalid USB adapter interface index")
    return index


@dataclass(frozen=True)
class RadioTarget:
    """The station and verified LAN path to retain across independent reservations."""

    adapter: str
    address: str
    route: Route
    ifindex: int

    def check_adapter(self) -> None:
        if _adapter_index(self.adapter) != self.ifindex:
            raise AdapterChanged("USB adapter changed between radio reservations")


def _lan_address(hostname: str) -> str:
    try:
        records: ResolveRecords = system_resolver(hostname, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError as error:
        error: OSError
        raise InvalidSetup("Cannot resolve the LAN Gateway") from error
    addresses: set[str] = {str(address[0]) for _, _, _, _, address in records}
    if len(addresses) != 1:
        raise InvalidSetup("Expected one Gateway LAN IPv4 address")
    return _checked_lan_address(addresses.pop())


def _checked_lan_address(address: str) -> str:
    try:
        ip: ipaddress.IPv4Address = ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError as error:
        error: ipaddress.AddressValueError
        raise InvalidSetup("Invalid Gateway LAN IPv4 address") from error
    if ip in SETUP_NETWORK or ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        raise InvalidSetup("Expected a unicast Gateway address outside the setup network")
    return str(ip)


def _route(address: str) -> Route:
    try:
        result: subprocess.CompletedProcess[bytes] = subprocess.run(
            ["ip", "-j", "-4", "route", "get", address], check=True, capture_output=True, timeout=5,
        )
        rows: Any = json.loads(result.stdout)
        if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
            row: dict[str, Any] = rows[0]
            dev: Any = row.get("dev")
            source: Any = row.get("prefsrc")
            gateway: str | None = row.get("gateway")
            table: str | int = row.get("table", "main")
            if ("gateway" in row and not isinstance(gateway, str)) or "via" in row or "nexthops" in row:
                raise InvalidSetup("Ambiguous host IPv4 route next hop")
            if gateway is not None:
                gateway = str(ipaddress.IPv4Address(gateway))
            if not ((isinstance(table, str) and table.strip()) or (type(table) is int and 0 < table <= 0xFFFFFFFF)):
                raise InvalidSetup("Invalid host IPv4 route table")
            if (isinstance(dev, str) and INTERFACE.fullmatch(dev) and dev != "lo"
                    and isinstance(source, str) and "linkdown" not in row.get("flags", [])):
                return Route(dev, source, gateway, table)
    except (OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
        error: OSError | subprocess.SubprocessError | TypeError | ValueError
        raise InvalidSetup("Cannot verify host IPv4 route with ip route get") from error
    raise InvalidSetup("Missing or ambiguous host IPv4 route")


def radio_target(settings: Path, config: DutConfig, *, previous: RadioTarget | None = None) -> RadioTarget:
    """Pin the LAN path before addressing the Gateway. Recheck it without DNS during a hotspot visit."""
    adapter: str = saved_adapter(settings)
    address: str = _lan_address(config.gw_hostname) if previous is None else _checked_lan_address(previous.address)
    route: Route = _route(address)
    if route.interface == adapter:
        raise InvalidSetup("Hotspot requires an independent LAN route to the Gateway and HTTP fixture")
    if previous is None:
        return RadioTarget(adapter, address, route, _adapter_index(adapter))
    if adapter != previous.adapter:
        raise AdapterChanged("Configured USB adapter changed between radio reservations")
    previous.check_adapter()
    if route != previous.route:
        raise InvalidSetup("LAN route changed between radio reservations")
    return previous


class _HotspotAdapter(HTTPAdapter):
    """Use the reserved station and lease even if another route appears during a request."""

    def __init__(self, radio: BenchRadio, lease: str) -> None:
        self.radio: BenchRadio = radio
        self.lease: str = lease
        super().__init__()

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **kwargs: Any) -> None:
        kwargs["socket_options"] = [(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.radio.adapter.encode() + b"\0")]
        kwargs["source_address"] = (self.lease, 0)
        super().init_poolmanager(connections, maxsize, block, **kwargs)

    def send(
        self, request: requests.PreparedRequest, stream: bool = False,
        timeout: float | tuple[float, float] | tuple[float, None] | None = None,
        verify: bool | str = True, cert: bytes | str | tuple[bytes | str, bytes | str] | None = None,
        proxies: Mapping[str, str] | None = None,
    ) -> requests.Response:
        if proxies:
            raise InvalidSetup("Hotspot traffic cannot use a proxy")
        if not (request.url or "").startswith(f"http://{SETUP_IP}/") or self.radio.lease != self.lease:
            raise InvalidSetup("Invalid hotspot destination or expired session")
        if self.radio.client.request("lease") != self.lease:
            raise InvalidSetup("Hotspot DHCP lease changed")
        return super().send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)


class BenchRadio:
    """One reserved radio. The service holds the actual target until the next scan or join."""

    def __init__(self, client: BenchClient, adapter: str, *, target: RadioTarget | None = None) -> None:
        self.client: BenchClient = client
        self.adapter: str = adapter
        self.target: RadioTarget | None = target
        self.lease: str | None = None
        self.frequency: int | None = None

    def scan(self, seconds: float, *, channel: int | None = None) -> str | None:
        budget: int = min(45000, int(seconds * 1000))
        if budget <= 0 or self.lease is not None:
            raise InvalidSetup("Scan requires time remaining and a disconnected station")
        self.frequency = None
        fields: dict[str, str | int] = {"milliseconds": budget}
        if channel is not None:
            fields["channel"] = str(channel)
        point: Any = self.client.request("scan", **fields)
        if point is None:
            return None
        if (not isinstance(point, list) or len(point) != 2 or not all(isinstance(v, str) for v in point)
                or not OCTETS_6_RE.fullmatch(point[0]) or int(point[0][:2], 16) & 1
                or not int(point[0].replace(":", ""), 16) or not re.fullmatch(r"24[0-9]{2}", point[1])
                or not 2412 <= int(point[1]) <= 2484 or channel not in (None, int(point[1]))):
            raise InvalidSetup("Invalid hotspot scan response")
        self.frequency = int(point[1])
        return str(point[0]).lower()

    def join(self) -> None:
        lease: Any = self.client.request("join")
        if (not isinstance(lease, str) or not re.fullmatch(r"10\.10\.0\.[1-9][0-9]{0,2}", lease)
                or not 2 <= int(lease.split(".")[-1]) <= 254):
            raise InvalidSetup("Invalid service DHCP lease")
        route: Route = _route(SETUP_IP)
        if route.interface != self.adapter or route.source != lease or route.gateway is not None:
            raise InvalidSetup("Unscoped hotspot route")
        self.lease = lease

    def bind(self, session: requests.Session) -> None:
        if not self.lease:
            raise InvalidSetup("No active hotspot lease")
        # Requests chooses an adapter again after each redirect, including scheme changes.
        adapter: _HotspotAdapter = _HotspotAdapter(self, self.lease)
        session.mount("http://", adapter)
        session.mount("https://", adapter)

    def leave(self) -> None:
        self.lease = None
        if self.client.terminal_error is None:
            self.client.confirm("leave")


def _finish_radio(client: BenchClient, target: RadioTarget) -> None:
    """Require both service cleanup and the original LAN route, even after a failed operation."""
    problems: list[str] = []
    cancelled: KeyboardInterrupt | None = None
    if client.terminal_error is None:
        try:
            client.confirm("close")
        except KeyboardInterrupt as interrupt:
            interrupt: KeyboardInterrupt
            cancelled = interrupt
        except InvalidSetup as error:
            error: InvalidSetup
            problems.append(str(error))
    elif isinstance(client.terminal_error, KeyboardInterrupt):
        cancelled = client.terminal_error
    elif client.radio_restored is False:
        problems.append("Bench service could not verify radio restoration")
    elif client.radio_restored is None:
        problems.append(f"Unverified restoration after service error: {client.terminal_error}")

    route_verified: bool = False
    try:
        route_verified = _route(target.address) == target.route
        if not route_verified:
            problems.append("Host LAN route changed during hotspot access")
    except InvalidSetup as route_error:
        route_error: InvalidSetup
        problems.append(str(route_error))
    if cancelled is not None:
        problems.insert(0, "Unverified restoration after an interrupted bench service exchange")
        raise RadioCleanupError(". ".join(problems), route_verified=route_verified) from cancelled
    if problems:
        raise RadioCleanupError(". ".join(problems), route_verified=route_verified)


def _probe_interface_binding(adapter: str) -> None:
    probe: socket.socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, adapter.encode() + b"\0")
    except (AttributeError, OSError) as error:
        error: AttributeError | OSError
        raise InvalidSetup("Host cannot bind unprivileged HTTP to the reserved USB adapter") from error


@contextmanager
def open_radio(
    settings: Path, config: DutConfig, lan_source: str, *, target: RadioTarget | None = None,
    reference: tuple[str, int] | None = None,
) -> Iterator[BenchRadio]:
    """Reserve the station for one visit. A later visit can reuse the verified LAN address."""
    ssid: str = config.wifi_ssid or ""
    if not 0 < len(ssid.encode()) < 32 or not ssid.isprintable():
        raise InvalidSetup("Bench radio requires a printable 1-31 byte wifi_ssid")
    client: BenchClient
    with bench_connection(assessment=config.gw_mac if reference else None) as client:
        current: RadioTarget = radio_target(settings, config, previous=target)
        if current.route.source != lan_source:
            raise InvalidSetup("Hotspot requires an independent LAN route to the Gateway and HTTP fixture")
        adapter: str = current.adapter
        suffix: str = config.gw_mac.replace(":", "")[-4:].upper()
        # The worker may already hold the reservation if its reply never arrives.
        try:
            reserved: Any = client.request("reserve", adapter=adapter, suffix=suffix, ssid=ssid)
            if reserved != adapter:
                raise InvalidSetup("Unexpected reserved Wi-Fi adapter")
            _probe_interface_binding(adapter)
            # The worker has now pinned its station. It must still be the one from preflight.
            current.check_adapter()
            client.confirm("take")
            if reference and client.request("reference", bssid=reference[0], frequency=reference[1]) is not True:
                raise InvalidSetup("Bench service rejected the reference AP")
            yield BenchRadio(client, adapter, target=current)
        finally:
            _finish_radio(client, current)
