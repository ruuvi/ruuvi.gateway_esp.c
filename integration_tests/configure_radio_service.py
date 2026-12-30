"""One isolated bench visit, capture or assessment per systemd socket connection."""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from contextlib import suppress
from ipaddress import IPv4Address
from pathlib import Path
from typing import NamedTuple

# The installed entry point runs under python3 -I -S. Only add its administrator-owned directory.
if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import configure_assessment as assessment
import configure_radio as linux_radio
from configure_evidence import (
    BENCH_INSTALL_HINT,
    INTERFACE,
    MAC,
    Config,
    Missing,
    json_object,
    require,
)
from configure_radio import AccessPoint, RadioConfig, ScanFailure

SOCKET_PATH = "/run/ruuvi-bench.sock"
POLICY = "/etc/ruuvi-bench.conf"
VERSION = 3
MAX_PACKET = 1024
MAX_ASSESSMENT_PACKET = 4096  # Includes up to 512 five-digit port IDs in a Wi-Fi recheck.
MAX_PCAP = 65536
DHCP_TIMEOUT = 60  # 20 s reset, 30 s UART, 3 s tail and scheduling margin
READY_TIMEOUT = 5
STOP_TIMEOUT = 5
INVALID = "invalid bench service message"
UNAVAILABLE = "bench service unavailable. Run systemctl status ruuvi-bench.socket to check the listener."


def receive(channel: socket.socket, limit: int = MAX_PACKET) -> dict:
    # SOCK_SEQPACKET preserves boundaries. An oversized datagram must never become a valid prefix.
    data = channel.recv(limit + 1)
    if not data:
        raise EOFError
    require(len(data) <= limit, INVALID)
    return json_object(data)


def send(channel: socket.socket, packet: dict) -> None:
    data = json.dumps(packet, allow_nan=False, separators=(",", ":")).encode("ascii")
    require(len(data) <= MAX_PACKET, INVALID)
    require(channel.send(data) == len(data), INVALID)


class RadioClient:
    """No shell, credentials, file descriptors, or caller-supplied command lines cross the socket."""

    def __init__(self, channel: socket.socket):
        self.channel = channel
        self.point: AccessPoint | None = None

    @classmethod
    def connect(cls) -> RadioClient:
        try:
            channel = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            try:
                channel.settimeout(5)
                channel.connect(SOCKET_PATH)
                credentials = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
                require(struct.unpack("iII", credentials)[1] == 0, "bench socket is not owned by a privileged peer")
                channel.settimeout(75)
                client = cls(channel)
                version = client.call("hello")
                require(type(version) is int and version == VERSION,
                        f"incompatible bench service version.\n{BENCH_INSTALL_HINT}")
                return client
            except (OSError, Missing):
                channel.close()
                raise
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise Missing(
                f"Cannot connect to {SOCKET_PATH}. The bench service is not installed or ruuvi-bench.socket is inactive.\n"
                f"{BENCH_INSTALL_HINT}"
            ) from error
        except PermissionError as error:
            raise Missing(
                f"Permission denied for {SOCKET_PATH}. Run id -nG to check for the ruuvi-bench group. "
                "If recently added, sign out and back in. Otherwise ask an administrator to check your socket access."
            ) from error
        except OSError as error:
            raise Missing(UNAVAILABLE) from error

    def call(self, operation: str, **fields):
        try:
            send(self.channel, {"op": operation, **fields})
            reply = receive(self.channel)
        except (OSError, EOFError, ValueError, Missing) as error:
            self.channel.close()
            raise Missing("bench service connection lost or invalid. Verify adapter restoration") from error
        if set(reply) == {"scan_error"} and operation == "scan":
            raise ScanFailure(reply["scan_error"])
        if set(reply) == {"error", "restored"} and type(reply["restored"]) is bool:
            require(isinstance(reply["error"], str), INVALID)
            detail = "" if reply["restored"] else ". Radio restoration unverified"
            raise Missing(reply["error"] + detail)
        if set(reply) == {"error"}:
            raise Missing(reply["error"])
        require(set(reply) == {"ok"}, INVALID)
        return reply["ok"]

    def reserve(self, cfg: Config) -> str:
        name = self.call("reserve", adapter=cfg.adapter, suffix=cfg.hotspot[-4:], ssid=cfg.ssid)
        require(isinstance(name, str) and INTERFACE.fullmatch(name) and name == cfg.adapter,
                "unexpected service adapter")
        return name

    def scan(self, deadline: float) -> AccessPoint | None:
        self.point = None
        budget = min(45000, int((deadline - time.monotonic()) * 1000))
        require(budget > 0, "USB Wi-Fi scan deadline expired")
        result = self.call("scan", milliseconds=budget)
        require(time.monotonic() < deadline, "USB Wi-Fi scan finished too late")
        if result is None:
            return None
        require(isinstance(result, list) and len(result) == 2 and all(isinstance(s, str) for s in result)
                and MAC.fullmatch(result[0]) and re.fullmatch(r"24[0-9]{2}", result[1]), INVALID)
        point = AccessPoint(*result)
        self.point = point
        return point

    def join(self, point: AccessPoint) -> str:
        require(self.point is not None and point == self.point, "association requires the latest scan")
        self.point = None
        lease = self.call("join")
        require(isinstance(lease, str) and re.fullmatch(r"10\.10\.0\.[1-9][0-9]{0,2}", lease)
                and 2 <= int(lease.split(".")[-1]) <= 254, "invalid service DHCP lease")
        return lease

    def leave(self) -> None:
        self.point = None
        require(self.call("leave") is True, "unconfirmed service disconnect")

    def close(self) -> None:
        try:
            require(self.call("close") is True, "unverified service restoration")
        finally:
            self.channel.close()


class Policy(NamedTuple):
    adapter: str
    suffix: str
    gw_mac: str = ""
    host: str = ""
    lan_only: bool = False


def read_policy() -> Policy:
    descriptor = os.open(POLICY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r", encoding="ascii") as stream:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022 and info.st_size <= 300,
                "unsafe bench policy file")
        fields = stream.read(301).split()
    if len(fields) == 2 and INTERFACE.fullmatch(fields[0]) and re.fullmatch("[0-9A-F]{4}", fields[1]):
        return Policy(*fields)  # Radio-only installations cannot start packet capture.
    lan_only = len(fields) == 4 and fields[0] == "-" and fields[3] == "lan"
    require((len(fields) == 3 or lan_only) and (fields[0] == "-" or INTERFACE.fullmatch(fields[0]))
            and MAC.fullmatch(fields[1]) and int(fields[1].replace(":", ""), 16)
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", fields[2]), "invalid bench policy")
    mac = fields[1].upper()
    return Policy(fields[0], mac.replace(":", "")[-4:], mac, fields[2], lan_only)


class Session:
    """Allow only the fixed radio lifecycle. Association targets come exclusively from fresh scans."""

    def __init__(self, adapter: str, suffix: str):
        self.adapter = adapter
        self.suffix = suffix
        self.radio: linux_radio.Radio | None = None
        self.taken = False
        self.point: AccessPoint | None = None
        self.scanned_at = 0.0
        self.assessment = False
        self.monitor: assessment.Monitor | None = None

    def reserve(self, request: dict) -> str:
        require(set(request) == {"op", "adapter", "suffix", "ssid"} and self.radio is None, INVALID)
        require(self.adapter != "-", f"service installed without radio support.\n{BENCH_INSTALL_HINT}")
        require(request["adapter"] == self.adapter and request["suffix"] == self.suffix,
                f"adapter or Gateway suffix differs from installed policy.\n{BENCH_INSTALL_HINT}")
        ssid = request["ssid"]
        require(isinstance(ssid, str) and 0 < len(ssid.encode()) < 32 and ssid.isprintable(), INVALID)
        hotspot = "Configure Ruuvi Gateway " + self.suffix
        require(ssid != hotspot, "reference and setup SSIDs must differ")
        cfg = RadioConfig(self.adapter, hotspot, ssid)
        station = linux_radio.Radio(cfg, log=lambda _: None)
        self.radio = station
        station.check_wifi()
        station.reserve_adapter()
        return self.adapter

    def dispatch(self, request: dict):
        operation = request.get("op")
        if operation == "reserve":
            return self.reserve(request)
        radio = self.radio
        if radio and self.assessment and self.taken and operation == "reference":
            require(self.monitor is None, INVALID)
            self.monitor = assessment.Monitor(radio, request)
            return True
        if self.monitor and operation == "monitor":
            require(set(request) == {"op"}, INVALID)
            self.point = None
            self.monitor.start()
            return True
        if self.monitor and operation == "station":
            require(set(request) == {"op"}, INVALID)
            self.monitor.remove()
            return True
        channel = None
        if radio and self.monitor and operation == "scan" and "channel" in request:
            channel = request["channel"]
            require(isinstance(channel, str) and channel in radio.frequencies, INVALID)
            request = {k: v for k, v in request.items() if k != "channel"}
        require(set(request) == ({"op", "milliseconds"} if operation == "scan" else {"op"}), INVALID)
        if operation == "hello" and radio is None:
            return VERSION
        if radio is None:
            raise Missing("reserve the bench first")
        radio.check_device()
        if self.assessment and operation == "refresh" and not self.taken:
            # Rescanning can require a local PolicyKit session. The operator only reads NM's cache.
            radio.check_station()
            linux_radio.command("nmcli", "-t", "-f", "BSSID", "device", "wifi", "list", "ifname",
                                self.adapter, "--rescan", "yes", timeout=35)
            radio.check_station()
            return True
        if operation == "take" and not self.taken:
            radio.take_adapter()
            self.taken = True
            return True
        require(self.taken, "radio is not available for this operation")
        if operation == "scan":
            self.point = None
            budget = request["milliseconds"]
            require(type(budget) is int and 0 < budget <= 45000, INVALID)
            if self.monitor:
                self.monitor.remove()
                if channel is None:
                    self.monitor.observed = False
            deadline = time.monotonic() + budget / 1000
            point = radio.scan(deadline) if channel is None else radio.scan(deadline, channel=channel)
            if self.monitor and channel is None:
                self.monitor.observed = True
            if point is None:
                return None
            self.point = point
            self.scanned_at = time.monotonic()
            return [point.bssid, point.frequency]
        if operation == "join":
            point, self.point = self.point, None
            if point is None or time.monotonic() - self.scanned_at > 5 or radio.lease is not None:
                raise Missing("association requires a fresh matching setup scan")
            radio.join(point)
            return radio.lease
        if operation == "lease":
            radio.check_lease()
            return radio.lease
        if operation == "leave":
            self.point = None
            require(radio.leave(), "radio disconnect unverified")
            return True
        raise Missing(INVALID)

    def close(self) -> bool:
        if self.radio and self.monitor:
            self.radio.cleanup("monitor interface", self.monitor.remove)
        return self.radio is None or not self.radio.close()


def dhcp_target(policy: Policy, request: dict) -> tuple[str, str]:
    """Resolve only the administrator's target. The caller cannot select a link or filter."""
    require(set(request) == {"op", "gw_mac", "ipv4"}, INVALID)
    require(policy.host and request["gw_mac"] == policy.gw_mac,
            f"DHCP requires matching gw_mac and gw_hostname in the installed policy.\n{BENCH_INSTALL_HINT}")
    try:
        rows = linux_radio.command("getent", "ahostsv4", policy.host).splitlines()
        addresses = {IPv4Address(row.split()[0]) for row in rows if row.strip()}
        require(len(addresses) == 1, "installed Gateway must resolve to one IPv4 address")
        address = addresses.pop()
        require(str(address) == request["ipv4"] and not (address.is_unspecified or address.is_loopback
                or address.is_multicast or address.is_reserved or address in linux_radio.SETUP_NET),
                "DUT LAN IPv4 does not match the installed Gateway. Check gw_hostname in both configurations")
        routes = json.loads(linux_radio.command("ip", "-j", "-4", "route", "get", str(address)))
        require(isinstance(routes, list) and len(routes) == 1 and isinstance(routes[0], dict),
                "missing or ambiguous DUT LAN route")
        route = routes[0]
        interface = route.get("dev")
        require(route.get("dst") == str(address) and route.get("type", "unicast") == "unicast"
                and not {"gateway", "via", "nexthops"} & route.keys() and "linkdown" not in route.get("flags", [])
                and isinstance(interface, str) and INTERFACE.fullmatch(interface)
                and interface not in ("any", "lo", policy.adapter), "DUT is not on this L2 segment")
        neighbors = json.loads(linux_radio.command("ip", "-j", "-4", "neigh", "show", "to", str(address),
                                                   "dev", interface))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Missing("DUT host, route or neighbor lookup failed. Check getent, ip and gw_hostname") from error
    message = "cannot identify DUT LAN MAC in on-link neighbor table"
    require(isinstance(neighbors, list) and len(neighbors) == 1 and isinstance(neighbors[0], dict), message)
    neighbor = neighbors[0]
    mac = neighbor.get("lladdr")
    require(neighbor.get("dst") == str(address) and neighbor.get("dev", interface) == interface
            and neighbor.get("state") in (["REACHABLE"], ["STALE"], ["DELAY"], ["PROBE"], ["PERMANENT"])
            and isinstance(mac, str) and MAC.fullmatch(mac) and mac.upper() != policy.gw_mac
            and int(mac.replace(":", ""), 16) and not int(mac[:2], 16) & 1, message)
    return interface, mac.lower()


def wait_for_listener(process: subprocess.Popen, interface: str) -> None:
    if process.stderr is None:
        raise Missing("tcpdump readiness pipe unavailable")
    diagnostic_fd = process.stderr.fileno()
    deadline = time.monotonic() + READY_TIMEOUT
    diagnostics = b""
    listener = re.compile(rb"(?m)^(?:tcpdump: )?listening on " + re.escape(interface.encode("ascii"))
                          + rb", link-type EN10MB(?: \(Ethernet\))?(?:, [^\r\n]*)?\r?\n")
    while len(diagnostics) < 4096:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([diagnostic_fd], [], [], remaining)[0]:
            break
        chunk = os.read(diagnostic_fd, 4096 - len(diagnostics))
        if not chunk:
            break
        diagnostics += chunk
        if process.poll() is not None:
            break
        if listener.search(diagnostics):
            return
    raise listener_failure(diagnostics, process.poll())


def listener_failure(diagnostics: bytes, status: int | None) -> Missing:
    """Only send known diagnostics. stderr may contain arbitrary interface or system details."""
    state = f"exit {status}" if status is not None else f"no confirmation within {READY_TIMEOUT}s"
    message = diagnostics.lower()
    if b"couldn't change to" in message or b"initgroups" in message or b"setgid" in message:
        reason = "user/group setup failed. Update the bench service unit for CAP_SETGID.\n" + BENCH_INSTALL_HINT
    elif b"permission denied" in message or b"operation not permitted" in message or b"permission to capture" in message:
        reason = "capture permission denied. Check service capabilities and the host security policy"
    elif b"no such device" in message or b"not up" in message:
        reason = "the selected LAN interface is absent or down"
    elif b"listening on" in message:
        reason = "expected a running listener on the selected interface with Ethernet link type EN10MB"
    else:
        reason = "check tcpdump and the selected LAN interface"
    return Missing(f"tcpdump readiness failed ({state}): {reason}")


def collect_dhcp(channel: socket.socket, process: subprocess.Popen) -> bytes:
    """Drain the child while the operator's process observes boot. Only an explicit stop returns data."""
    if process.stdout is None:
        raise Missing("tcpdump capture pipe unavailable")
    capture_fd = process.stdout.fileno()
    deadline = time.monotonic() + DHCP_TIMEOUT
    data = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        require(remaining > 0, "DHCP capture timed out")
        readers = select.select([channel.fileno(), capture_fd], [], [], remaining)[0]
        require(readers, "DHCP capture timed out")
        if channel.fileno() in readers:
            require(receive(channel) == {"op": "dhcp_stop"}, INVALID)
            break
        chunk = os.read(capture_fd, 8192)
        require(chunk, "tcpdump exited before intentional capture stop")
        data.extend(chunk)
        require(len(data) <= MAX_PCAP, "DHCP capture exceeded the size limit")
    require(process.poll() is None, "tcpdump exited before intentional capture stop")
    process.terminate()
    tail, diagnostics = process.communicate(timeout=STOP_TIMEOUT)
    require(process.returncode == 0 and re.search(rb"(?m)^0 packets dropped by kernel\s*$", diagnostics)
            and not re.search(rb"(?m)^64 packets captured\s*$", diagnostics),
            "tcpdump did not confirm a clean stop without dropped packets")
    data.extend(tail)
    require(0 < len(data) <= MAX_PCAP, "empty or oversized DHCP capture")
    return bytes(data)


def tcpdump_command(interface: str | None, mac: str) -> list[str]:
    require(shutil.which("tcpdump"), "tcpdump is missing. Install tcpdump on the bench")
    # Keep the service UID. Ubuntu tcpdump still calls initgroups(), which needs CAP_SETGID.
    # Write raw packets only to our pipe and never enter promiscuous mode.
    source = ["-r", "-"] if interface is None else ["-i", interface]
    return ["tcpdump", "-Z", "root", "-p", *source, "-n", "-s", "0", "-U", "-c", "64", "-w", "-",
            "ip and ether broadcast and dst host 255.255.255.255 and ether src", mac,
            "and udp and ((src port 68 and dst port 67) or (src port 67 and dst port 68))"]


def check_dhcp_tool() -> None:
    """Exercise the installed unit's tcpdump startup and filter using only an empty Ethernet PCAP."""
    header = struct.pack("=IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    try:
        result = subprocess.run(tcpdump_command(None, "02:00:00:00:00:01"), input=header,
                                capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise Missing("tcpdump offline startup check failed. Check the installed capture tool") from error
    if result.returncode:
        raise listener_failure(result.stderr, result.returncode)
    require(result.stdout == header, "tcpdump did not return the expected empty Ethernet PCAP")


def serve_dhcp(channel: socket.socket, policy: Policy, request: dict) -> None:
    interface, mac = dhcp_target(policy, request)
    command = tcpdump_command(interface, mac)
    channel.settimeout(5)
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0) as process:
            try:
                wait_for_listener(process, interface)
                send(channel, {"ok": {"interface": interface, "ethernet_mac": mac}})
                data = collect_dhcp(channel, process)
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, subprocess.SubprocessError) as error:
        raise Missing("DHCP capture failed. Check tcpdump and the bench service") from error
    # Keep control records small. One separate SOCK_SEQPACKET record carries the entire capture.
    send(channel, {"ok": len(data)})
    require(channel.send(data) == len(data), INVALID)


def serve(channel: socket.socket, policy: Policy) -> bool:
    """Always unwind the lease and station, including on EOF, idle timeout or a rejected request."""
    session = Session(policy.adapter, policy.suffix)
    acknowledged = False
    failure = None
    channel.settimeout(900)
    try:
        while True:
            request = receive(channel, MAX_ASSESSMENT_PACKET if session.assessment else MAX_PACKET)
            if request == {"op": "close"}:
                acknowledged = True
                break
            if request.get("op") == "lan_assessment":
                require(not session.assessment and session.radio is None and policy.host
                        and (policy.lan_only or policy.adapter != "-")
                        and request == {"op": "lan_assessment", "gw_mac": policy.gw_mac},
                        "requires full or LAN-only policy with matching gw_mac and gw_hostname")
                send(channel, {"ok": assessment.LAN_VERSION})
                channel.settimeout(30)
                request = receive(channel, MAX_ASSESSMENT_PACKET)
                if request == {"op": "tools"}:
                    check_dhcp_tool()
                assessment.lan(channel, request, policy, dhcp_target, wait_for_listener, send, receive, lan_only=True)
                break
            if request.get("op") == "assessment":
                require(not session.assessment and session.radio is None and policy.host and policy.adapter != "-"
                        and request == {"op": "assessment", "gw_mac": policy.gw_mac},
                        "requires full Gateway policy with matching gw_mac, gw_hostname and adapter")
                session.assessment = True
                send(channel, {"ok": assessment.VERSION})
                continue
            if session.assessment and request.get("op") in ("tools", "ntp", "udp"):
                require(session.radio is None, INVALID)
                if request["op"] == "tools":
                    check_dhcp_tool()
                assessment.lan(channel, request, policy, dhcp_target, wait_for_listener, send, receive)
                break
            if session.assessment and request.get("op") == "capture":
                if session.monitor is None:
                    raise Missing(INVALID)
                session.monitor.capture(channel, request, send)
                continue
            if request == {"op": "dhcp_check"}:
                require(session.radio is None, INVALID)
                require(policy.host, f"DHCP is disabled. Set gw_hostname in secrets.json.\n{BENCH_INSTALL_HINT}")
                check_dhcp_tool()
                acknowledged = True
                break
            if request.get("op") == "dhcp_start":
                require(session.radio is None, INVALID)
                serve_dhcp(channel, policy, request)
                break
            try:
                result = session.dispatch(request)
            except ScanFailure as error:
                send(channel, {"scan_error": str(error)})
            else:
                send(channel, {"ok": result})
    except (EOFError, ConnectionError, socket.timeout):
        pass
    except Missing as error:
        failure = str(error)
    except (OSError, ValueError, subprocess.SubprocessError):
        failure = "bench service failure. Check the dedicated USB station and installed tools"
    finally:
        restored = session.close()
    # A failed operation and a failed cleanup are independent. Report both only
    # after releasing the reservation. Keep the original v3 / LAN wire formats.
    if failure or not restored or acknowledged:
        response = {"ok": True}
        if failure and session.assessment and session.radio is not None:
            response = {"error": failure, "restored": restored}
        elif not restored:
            response = {"error": "bench service could not verify radio restoration"}
        elif failure:
            response = {"error": failure}
        try:
            send(channel, response)
        except OSError:
            pass
    return restored


def install_shutdown_handler(channel: socket.socket) -> None:
    def stop(_signum, _frame):
        # Wake both idle reads and stalled evidence writes. Do not interrupt
        # cleanup registration or raise if the channel has already closed.
        with suppress(OSError):
            channel.shutdown(socket.SHUT_RDWR)

    signal.signal(signal.SIGTERM, stop)


def run_service() -> int:
    require(sys.flags.isolated and sys.flags.no_site and os.geteuid() == 0, "use the installed systemd unit")
    os.environ.clear()
    os.environ.update(PATH="/usr/sbin:/usr/bin:/sbin:/bin", LC_ALL="C")
    with socket.socket(fileno=0) as channel:
        require(channel.family == socket.AF_UNIX and channel.type == socket.SOCK_SEQPACKET, INVALID)
        install_shutdown_handler(channel)
        try:
            policy = read_policy()
            linux_radio.Radio.check_privileges()
            if policy.adapter != "-":
                linux_radio.Radio.check_tools()
        except (OSError, ValueError, Missing, subprocess.SubprocessError):
            send(channel, {"error": "check installed bench policy, privileges and radio tools"})
            return 1
        if not serve(channel, policy):
            print("Bench radio restoration failed", file=sys.stderr)
            return 1
    return 0


def check_access(*, dhcp: bool) -> None:
    client = RadioClient.connect()
    if not dhcp:
        client.close()
        return
    with client.channel:
        try:
            require(client.call("dhcp_check") is True, INVALID)
        except Missing as error:
            if str(error) == "reserve the bench first":
                raise Missing(f"Update the installed service to enable the DHCP check.\n{BENCH_INSTALL_HINT}") from error
            raise


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        raise SystemExit(run_service())
    if sys.argv[1:] not in (["--check"], ["--check-dhcp"]):
        raise SystemExit("Use --check for service access or --check-dhcp for offline tcpdump startup.")
    check_dhcp = sys.argv[1] == "--check-dhcp"
    try:
        check_access(dhcp=check_dhcp)
    except Missing as problem:
        raise SystemExit(str(problem)) from None
    print("Offline DHCP tool check passed. No interface opened." if check_dhcp
          else "Bench service available. No radio reserved.")
