"""Privileged acquisition for the fixed CRA LAN and radio profiles. No caller commands or paths."""

from __future__ import annotations

import json
import re
import select
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Iterator

import configure_radio as radio
from configure_evidence import MAC, Missing, require

VERSION = 7
LAN_VERSION = 6
MONITOR = "wpsmon0"
MONITOR_PATH = Path("/sys/class/net", MONITOR)
INVALID = "invalid assessment request"
DURATIONS = {"router": 2, "control": 6, "extend": 12, "window": 120}
MAX_CAPTURE = 16 * 1024 * 1024
MAX_OUTPUT = 512 * 1024 * 1024
MAX_XML = 64 * 1024 * 1024


def unicast(value: object) -> str:
    if not isinstance(value, str) or not MAC.fullmatch(value):
        raise Missing(INVALID)
    require(int(value.replace(":", ""), 16) and not int(value[:2], 16) & 1, INVALID)
    return value.lower()


def send_file(channel: socket.socket, stream: IO[bytes], size: int) -> None:
    stream.seek(0)
    while size:
        block = stream.read(min(size, 32768))
        require(block and channel.send(block) == len(block), "incomplete bench evidence transfer")
        size -= len(block)


@contextmanager
def child(command: list[str], stdout, stderr) -> Iterator[subprocess.Popen]:
    """Reap even on disconnect, timeout, abort or failed readiness."""
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, bufsize=0) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def wait(channel: socket.socket, process: subprocess.Popen, timeout: int, progress=None) -> int:
    started = time.monotonic()
    last = started
    while process.poll() is None:
        now = time.monotonic()
        require(now - started < timeout, "bench acquisition timed out")
        if select.select([channel], [], [], 0.25)[0]:
            # No further input is valid until this child exits. Also catches peer EOF.
            raise EOFError
        if progress and now - last >= 10:
            progress(int(now - started))
            last = now
    return process.returncode


def phy(interface: str) -> str:
    match = re.search(r"(?m)^\s*wiphy (\d+)$", radio.command("iw", "dev", interface, "info"))
    if not match:
        raise Missing("cannot identify reserved Wi-Fi PHY")
    return match[1]


class Monitor:
    """One service-created interface on the locked station's PHY, tied to a fresh reference scan."""

    def __init__(self, station: radio.Radio, request: dict):
        require(set(request) == {"op", "bssid", "frequency"} and type(request["frequency"]) is int
                and str(request["frequency"]) in station.frequencies and not station.lease, INVALID)
        station.check_device()
        self.station = station
        self.created = False
        self.add_timed_out = False
        self.index = None
        self.observed = False
        self.phy = phy(station.wifi)
        require(re.search(r"(?m)^\s*\* monitor\s*$", radio.command("iw", "phy", "phy" + self.phy, "info")),
                "the reserved Wi-Fi adapter lacks monitor mode")
        station.reference_mac = unicast(request["bssid"])
        station.reference_frequency = str(request["frequency"])

    @staticmethod
    def initial_index() -> int:
        # Pin the index immediately after creation. Never wait for the name to
        # reappear or accept a new index during retries, even on the same PHY.
        try:
            return int((MONITOR_PATH / "ifindex").read_text(encoding="ascii"))
        except OSError:
            return socket.if_nametoindex(MONITOR)

    def owned(self) -> str:
        self.station.check_device()
        require(self.index is not None, "unknown monitor interface index")
        for attempt in range(3):
            try:
                require(socket.if_nametoindex(MONITOR) == self.index, "monitor interface missing or replaced")
                break
            except OSError as error:
                if attempt == 2:
                    raise Missing("cannot verify monitor interface index") from error
                time.sleep(0.05)
        info = radio.command("iw", "dev", MONITOR, "info")
        require(re.search(r"(?m)^\s*type monitor$", info) and re.search(rf"(?m)^\s*wiphy {self.phy}$", info),
                "wrong monitor type or PHY")
        return info

    def verify(self) -> None:
        require(re.search(rf"(?m)^\s*channel \d+ \({self.station.reference_frequency} MHz\)", self.owned()),
                "monitor is off the selected channel")

    def remove(self) -> None:
        if self.add_timed_out:
            # The kernel may have completed the add. Without a confirmed
            # creation we cannot claim or delete an interface by name.
            require(not MONITOR_PATH.exists(), "monitor creation unverified")
            self.add_timed_out = False
        if self.created:
            self.owned()
            self.station.change("iw", "dev", MONITOR, "del")
            require(not MONITOR_PATH.exists(), "monitor removal unverified")
            self.index = None
            self.created = False

    def start(self) -> None:
        require(self.observed and not self.station.lease, "monitor requires a reference scan and no lease")
        if not self.created:
            require(not MONITOR_PATH.exists(), "wpsmon0 is already in use")
            self.station.change("ip", "link", "set", "dev", self.station.wifi, "down")
            try:
                self.station.change("iw", "dev", self.station.wifi, "interface", "add", MONITOR, "type", "monitor")
            except subprocess.TimeoutExpired as error:
                self.add_timed_out = True
                raise Missing("monitor creation timed out") from error
            self.created = True
            try:
                self.index = self.initial_index()
            except (OSError, ValueError) as error:
                raise Missing("cannot record monitor interface index") from error
        frequency = self.station.reference_frequency
        for attempt in range(6):
            self.owned()
            try:
                self.station.change("ip", "link", "set", "dev", MONITOR, "up")
                if attempt:
                    alternative = "2437" if frequency == "2412" else "2412"
                    if alternative in self.station.frequencies:
                        with suppress(subprocess.SubprocessError):
                            self.station.change("iw", "dev", MONITOR, "set", "freq", alternative)
                self.station.change("iw", "dev", MONITOR, "set", "freq", frequency)
                self.verify()
                return
            except (Missing, subprocess.SubprocessError):
                if attempt == 5:
                    raise
                time.sleep(1)

    def capture(self, channel, request: dict, send) -> None:
        purpose = request.get("purpose")
        if not isinstance(purpose, str) or purpose not in DURATIONS:
            raise Missing(INVALID)
        require(self.observed and not self.station.lease, INVALID)
        fields = {"op", "purpose"} if purpose == "router" else {"op", "purpose", "station"}
        require(set(request) == fields, INVALID)
        seconds = DURATIONS[purpose]
        expression = f"type mgt subtype beacon and wlan addr2 {self.station.reference_mac}"
        if purpose != "router":
            station = unicast(request["station"])
            require(station != self.station.reference_mac, INVALID)
            expression = f"(type mgt subtype probe-req and wlan addr2 {station}) or ({expression})"
        limit = 15000 if purpose == "window" else 12000
        command = ["dumpcap", "-q", "-i", MONITOR, "-y", "IEEE802_11_RADIO", "-p", "-f", expression,
                   "-a", f"duration:{seconds}", "-a", f"filesize:{limit}", "-w", "-"]
        self.verify()
        with tempfile.TemporaryFile() as data, tempfile.TemporaryFile() as diagnostic:
            start = time.time()
            with child(command, data, diagnostic) as process:
                code = wait(channel, process, seconds + 15)
            end = time.time()
            self.verify()
            diagnostic.seek(max(0, diagnostic.tell() - 384))
            message = diagnostic.read(384).decode("ascii", "replace")
            message = re.sub(r"[^\x20-\x7e\n]", "?", message)
            require(code == 0, f"dumpcap failed ({code}): {message}")
            size = data.tell()
            require(0 < size <= MAX_CAPTURE, "empty or oversized monitor evidence")
            send(channel, {"ok": {"start": start, "end": end, "size": size, "stderr": message}})
            send_file(channel, data, size)


def ntp(channel, interface: str, mac: str, address: str, host: str, ready, send, receive) -> None:
    route, = json.loads(radio.command("ip", "-j", "-4", "route", "get", address))
    require(route.get("dev") == interface and route.get("prefsrc") == host and isinstance(host, str),
            "NTP destination must be the local LAN source")
    expression = (f"ip and ether src {mac} and src host {address} and dst host {host} and "
                  "udp dst port 123 and udp[4:2] = 56 and (udp[8] & 7) = 3")
    command = ["tcpdump", "-Z", "root", "-p", "-i", interface, "-nn", "-l", "-s", "0", "-c", "1", expression]
    with child(command, subprocess.PIPE, subprocess.PIPE) as process:
        ready(process, interface)
        send(channel, {"ok": {"ready": True, "command": command}})
        channel.settimeout(60)
        require(receive(channel) == {"op": "collect"}, INVALID)
        require(wait(channel, process, 25) == 0, "could not capture the Gateway NTP request")
        output, errors = process.communicate(timeout=2)
        require(0 < len(output) < 512, "missing or unexpected NTP evidence")
        send(channel, {"ok": [output.decode("ascii"), errors[:256].decode("ascii", "replace")]})


def udp_profile(request: dict, xml: Path, *, lan_only: bool = False) -> tuple[list[str], int]:
    """Mirror only the existing runner profiles. The LAN target has already passed the policy check."""
    base = ["nmap", "--privileged", "-sU", "-Pn", "-n"]
    if request == {"op": "udp", "phase": "probe"}:
        return base + ["--max-retries", "0", "--host-timeout", "10s", "-p", "1", "-oX", "-", "127.0.0.1"], 15
    phase = request.get("phase")
    if not isinstance(phase, str) or phase not in ("full", "confirmation", "recheck"):
        raise Missing(INVALID)
    require(request.get("transport") in ("Ethernet", "Wi-Fi"), INVALID)
    wifi = request["transport"] == "Wi-Fi"
    fields = {"op", "phase", "transport", "ipv4", "link_mac"}
    require(set(request) == (fields if phase == "full" else fields | {"ports"}), INVALID)
    ports = "1-65535"
    if phase != "full":
        ports = request["ports"]
        require(isinstance(ports, str) and re.fullmatch(r"[1-9][0-9]{0,4}(?:,[1-9][0-9]{0,4})*", ports), INVALID)
        values = [int(token) for token in ports.split(",")]
        require(values == sorted(set(values)) and values[-1] <= 65535, INVALID)
        require((phase == "confirmation" and len(values) == 1) or
                (phase == "recheck" and wifi and len(values) <= 512), INVALID)
    confirmation = phase == "confirmation"
    recheck = phase == "recheck"
    wifi_timeout = 2100 if lan_only else 3600
    timeout = {"confirmation": 60, "recheck": 120, "full": wifi_timeout if wifi else 1800}[phase]
    command = base + ["--reason"]
    if not recheck:
        command.append("-sV")
    if not confirmation:
        command.append("-d3")
    if not recheck:
        command.append("--defeat-icmp-ratelimit")
    if not confirmation or (wifi and not lan_only):
        command += ["--scan-delay", "8ms" if wifi else "5ms"]
    if not (lan_only and confirmation):
        command += ["--stats-every", "30s"]
    command += ["--max-retries", "2" if confirmation and not lan_only else "1",
                "--host-timeout", f"{timeout}s", "-p", ports, "-oX", str(xml), request["ipv4"]]
    return command, timeout + 30


def udp(channel, request: dict, send, *, lan_only: bool = False) -> None:
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        xml = Path(directory) / "result.xml"
        command, timeout = udp_profile(request, xml, lan_only=lan_only)
        xml.touch(mode=0o600)

        def progress(elapsed: int) -> None:
            require(max(out.tell(), err.tell()) <= MAX_OUTPUT and xml.stat().st_size <= MAX_XML, "oversized output")
            with xml.open("rb") as partial:
                partial.seek(max(0, xml.stat().st_size - 8192))
                tail = partial.read(8192)
            send(channel, {"ok": {"elapsed": elapsed, "tail": len(tail)}})
            if tail:
                require(channel.send(tail) == len(tail), "incomplete progress transfer")

        with child(command, out, err) as process:
            code = wait(channel, process, timeout, progress)
        sizes = [xml.stat().st_size, out.tell(), err.tell()]
        require(sizes[0] <= MAX_XML and max(sizes) <= MAX_OUTPUT, "oversized UDP evidence")
        send(channel, {"ok": {"code": code, "sizes": sizes}})
        with xml.open("rb") as stream:
            for file, size in zip((stream, out, err), sizes):
                send_file(channel, file, size)


def lan(channel, request: dict, policy, target, ready, send, receive, *, lan_only: bool = False) -> None:
    """One short-lived LAN request per session. Never retain a radio across long-running checks."""
    channel.settimeout(30)
    if request == {"op": "tools"}:
        tools = ("tcpdump", "nmap") if lan_only else ("dumpcap", "tcpdump", "nmap")
        for name in tools:
            require(shutil.which(name), f"install {name} on the bench")
        version = re.search(r"Nmap version (\d+)\.(\d+)", radio.command("nmap", "--version"))
        if not version or tuple(map(int, version.groups())) < (7, 40):
            raise Missing("bench service requires Nmap 7.40 or newer")
        if not lan_only:
            require(not MONITOR_PATH.exists(), "wpsmon0 is already in use")
        send(channel, {"ok": version[0]})
        return
    if request == {"op": "udp", "phase": "probe"}:
        udp(channel, request, send, lan_only=lan_only)
        return
    address = request.get("ipv4")
    pin = lan_only and request == {"op": "target", "ipv4": address}
    if not isinstance(address, str) or not (pin or request.get("op") in ("ntp", "udp")):
        raise Missing(INVALID)
    interface, mac = target(policy, {"op": "dhcp_start", "gw_mac": policy.gw_mac, "ipv4": address})
    if pin:
        # Pin the on-link neighbor after authenticated LAN preflight, even without a hotspot visit.
        send(channel, {"ok": mac})
        return
    require(unicast(request.get("link_mac")) == mac, "active LAN MAC differs from verified Gateway identity")
    if request["op"] == "ntp":
        require(set(request) == {"op", "ipv4", "link_mac", "host"}, INVALID)
        ntp(channel, interface, mac, address, request["host"], ready, send, receive)
    else:
        udp(channel, request, send, lan_only=lan_only)
