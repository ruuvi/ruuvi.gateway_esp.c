"""Dedicated Linux radio and channel-scoped observation for test 5.6-1-2 c."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, BinaryIO, Callable, Iterator, TextIO

from lib.errors import InvalidSetup
from lib.evidence import EvidenceLog
from lib.models import DutConfig

WINDOW_SECONDS: int = 120
CONTROL_SAMPLE_SECONDS: int = 6
CONTROL_MAX_SECONDS: int = 18
MAX_BEACON_GAP: float = 3.0
MAX_BYTES: int = 16 * 1024 * 1024


def mac(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", value):
        raise ValueError("invalid 802.11 MAC address")
    if int(value[:2], 16) & 1 or value == "00:00:00:00:00:00":
        raise ValueError("a unicast 802.11 MAC address is required")
    return value.lower()


def read_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"missing WPS settings or identity file: {path}")
    with path.open("rb") as stream:
        raw: bytes = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("WPS configuration or identity file exceeds 64 KiB")
    value: Any = json.loads(raw)
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def capture_hash(path: Path) -> str:
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_BYTES:
        raise ValueError("missing, empty, or oversized capture artifact")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_tool(command: list[str], timeout: int, *, stdout: int = subprocess.PIPE) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=True, stdout=stdout, stderr=subprocess.PIPE, encoding="utf-8",
                          errors="replace", timeout=timeout,
                          env={**os.environ, "LC_ALL": "C"})


def inspect_frames(path: Path, station: str, bssid: str, frequency: int, *,
                   timeout: int = 30) -> tuple[int, list[float], bool]:
    """Read only DUT probe requests and reference beacons; unsupported probe evidence is inconclusive."""
    selector: str = (f"(wlan.fc.type_subtype == 4 && wlan.ta == {station}) || "
                     f"(wlan.fc.type_subtype == 8 && wlan.ta == {bssid} && wlan.bssid == {bssid})")
    fields: tuple[str, ...] = ("frame.time_epoch", "radiotap.channel.freq", "wlan.ta", "wlan.wfa.ie.type",
                               "wps.request_type", "wps.device_password_id", "radiotap.flags.badfcs",
                               "frame.cap_len", "frame.len", "_ws.malformed")
    command: list[str] = ["tshark", "-n", "-r", str(path), "-Y", selector, "-T", "fields"]
    field: str
    for field in fields:
        command.extend(["-e", field])
    result: subprocess.CompletedProcess[str] = run_tool(command, timeout)
    probes: int = 0
    beacons: list[float] = []
    ambiguous: bool = False
    row: str
    for row in result.stdout.splitlines():
        cells: list[str] = row.split("\t")
        if len(cells) != len(fields):
            raise ValueError("incomplete radio metadata")
        timestamp: str
        mhz: str
        sender: str
        ie_types: str
        request: str
        password_id: str
        bad_fcs: str
        cap_len: str
        wire_len: str
        malformed: str
        timestamp, mhz, sender, ie_types, request, password_id, bad_fcs, cap_len, wire_len, malformed = cells
        if mhz != str(frequency) or bad_fcs not in ("", "0") or cap_len != wire_len or malformed:
            ambiguous = True
            continue
        if sender.lower() == bssid:
            epoch: float = float(timestamp)
            if math.isfinite(epoch):
                beacons.append(epoch)
            else:
                ambiguous = True
        elif sender.lower() == station and (request or password_id or "0x04" in ie_types.split(",")):
            if request and password_id and int(request, 0) == 1 and int(password_id, 0) == 4:
                probes += 1
            else:
                ambiguous = True
    return probes, beacons, ambiguous


def verify_monitor(interface: str, frequency: int) -> None:
    status: str = run_tool(["iw", "dev", interface, "info"], 5).stdout
    mode: re.Match[str] | None = re.search(r"(?m)^[ \t]*type[ \t]+([^\n]+)$", status)
    channel: re.Match[str] | None = re.search(r"(?m)^[ \t]*channel[ \t]+([^\n]+)$", status)
    observed_mode: str = mode[1].strip() if mode else "unreported"
    observed_channel: str = channel[1].strip() if channel else "unreported"
    if observed_mode != "monitor" or not re.match(rf"\d+ \({frequency} MHz\)", observed_channel):
        raise ValueError(f"expected monitor interface {interface} at {frequency} MHz; "
                         f"iw reported type {observed_mode}, channel {observed_channel}")


def validate_control(settings: Path, dut: DutConfig, firmware: str,
                     evidence: EvidenceLog) -> tuple[str, str, str, int]:
    options: dict[str, Any] = read_object(settings)
    info: dict[str, Any] = read_object(settings.parent / options["dut_info"])
    if (info.get("DEVICE_ID", "").lower() != dut.gw_id.lower()
            or info.get("DEVICE_ADDR", "").lower() != dut.gw_mac.lower()):
        raise ValueError("saved hotspot info.json does not match the verified DUT")
    if not firmware or info.get("ESP_FW") != firmware:
        raise ValueError("saved hotspot info.json firmware differs from the authenticated baseline")
    station: str = mac(info["WIFI_MAC"])
    reference: str = mac(options["reference_bssid"])
    if station in (reference, mac(info["ETHERNET_MAC"]), info["DEVICE_ADDR"].lower()):
        raise ValueError("the Wi-Fi station must be distinct from the reference AP and other DUT identities")
    interface: str = options["monitor"]
    frequency: int = options["frequency_mhz"]
    if not isinstance(interface, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}", interface):
        raise ValueError("invalid monitor interface")
    if type(frequency) is not int or frequency not in (*range(2412, 2473, 5), 2484):
        raise ValueError("expected a 2.4 GHz channel centre frequency in MHz")

    control: Path = settings.parent / options["positive_control"]
    checksum: str = capture_hash(control)
    probes: int
    beacons: list[float]
    ambiguous: bool
    probes, beacons, ambiguous = inspect_frames(control, station, reference, frequency)
    evidence.write("WPS POSITIVE CONTROL", {"artifact": str(control), "sha256": checksum, "station": station,
                                            "reference_bssid": reference, "frequency_mhz": frequency,
                                            "monitor": interface, "firmware": firmware,
                                            "enrollee_probes": probes, "beacons": len(beacons)})
    if not probes or not beacons or ambiguous:
        raise ValueError("positive control did not verify this DUT and reference AP on the specified channel")
    return station, reference, interface, frequency


@dataclass(frozen=True)
class ObservationWindow:
    verdict: str
    detail: str
    retryable: bool = False


def observe_wps(settings: Path, dut: DutConfig, firmware: str, evidence: EvidenceLog,
                last_config_read: float, *, report: Callable[[str], None]) -> tuple[str, str]:
    station: str
    reference: str
    interface: str
    frequency: int
    station, reference, interface, frequency = validate_control(settings, dut, firmware, evidence)
    # A GET of ruuvi.json arms the v1.17.7 60-second configuration-mode timer.
    quiet_remaining: float = last_config_read + 65 - time.monotonic()
    if quiet_remaining > 0:
        time.sleep(quiet_remaining)
    window: ObservationWindow = _observe_window(station, reference, interface, frequency, evidence, attempt=1)
    if window.retryable:
        report(f"WPS observation inconclusive ({window.detail}). Repeating the full {WINDOW_SECONDS}-second "
               "observation once. No operator action needed.")
        window = _observe_window(station, reference, interface, frequency, evidence, attempt=2)
    return window.verdict, window.detail


def _observe_window(station: str, reference: str, interface: str, frequency: int, evidence: EvidenceLog,
                    *, attempt: int) -> ObservationWindow:
    """Keep every attempt independent, with its own monitor checks, timestamps and private artifact."""
    verify_monitor(interface, frequency)
    capture_filter: str = (f"(type mgt subtype probe-req and wlan addr2 {station}) or "
                           f"(type mgt subtype beacon and wlan addr2 {reference})")
    command: list[str] = ["dumpcap", "-q", "-i", interface, "-y", "IEEE802_11_RADIO", "-p", "-f", capture_filter,
                          "-a", f"duration:{WINDOW_SECONDS}", "-a", "filesize:15000", "-w", "-"]
    with tempfile.NamedTemporaryFile(mode="wb", dir=evidence.path.parent, prefix=evidence.path.stem + "_wps_",
                                     suffix=".pcapng", delete=False) as file:
        artifact: Path = Path(file.name)
        evidence.write("WPS CAPTURE ARTIFACT", str(artifact))
        start: float = time.time()
        try:
            captured: subprocess.CompletedProcess[str] = run_tool(command, WINDOW_SECONDS + 15, stdout=file.fileno())
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            reason: str = (f"exit {error.returncode}" if isinstance(error, subprocess.CalledProcessError)
                           else f"timeout after {error.timeout}s")
            diagnostic: str = (error.stderr.decode("utf-8", errors="replace")
                               if isinstance(error.stderr, bytes) else error.stderr or "")
            evidence.write("WPS DUMPCAP ERROR", {"command": command, "reason": reason, "stderr": diagnostic,
                                                 "artifact": str(artifact)})
            return ObservationWindow("ERROR", f"dumpcap {reason}: {diagnostic.strip()[-1000:] or 'no stderr diagnostic'}")
        end: float = time.time()
    evidence.write("WPS DUMPCAP", {"command": command, "stderr": captured.stderr})
    checksum: str = capture_hash(artifact)
    probes: int
    beacons: list[float]
    ambiguous: bool
    probes, beacons, ambiguous = inspect_frames(artifact, station, reference, frequency)
    stats: re.Match[str] | None = re.search(
        rf"Packets received/dropped on interface '{re.escape(interface)}':\s*(\d+)/(\d+)\b", captured.stderr)
    drops: int | None = int(stats[2]) if stats else None
    times: list[float] = [start, *beacons, end]
    gaps: list[float] = [right - left for left, right in zip(times, times[1:])]
    longest: float = max(gaps)
    gap_index: int = gaps.index(longest)
    gap_start: float = times[gap_index] - start
    evidence.write("WPS INITIALIZED OBSERVATION", {"attempt": attempt, "artifact": str(artifact), "sha256": checksum,
                   "start_epoch_utc": start, "end_epoch_utc": end, "frequency_mhz": frequency, "station": station,
                   "enrollee_probes": probes, "beacons": len(beacons), "max_beacon_gap_s": longest,
                   "max_beacon_gap_start_s": gap_start, "min_beacon_gap_s": min(gaps),
                   "dropped": drops, "ambiguous_frames": ambiguous})
    if probes:
        return ObservationWindow("FAIL", f"{probes} DUT WPS push-button enrollee probe(s) on {frequency} MHz")
    verify_monitor(interface, frequency)
    # Never let a clean retry erase questionable DUT frames or invalid capture metadata.
    errors: list[str] = []
    if ambiguous:
        errors.append("ambiguous DUT probe or invalid radio frame metadata")
    if drops is None:
        errors.append("dumpcap did not report a drop count")
    if end - start < WINDOW_SECONDS - 1:
        errors.append(f"short capture ({end - start:.3f} s of {WINDOW_SECONDS} s)")
    if min(gaps) < 0:
        errors.append(f"out-of-order or out-of-window beacon timestamps (minimum gap {min(gaps):.6f} s)")
    loss: list[str] = []
    if drops:
        loss.append(f"dumpcap reported {drops} dropped packets")
    if not beacons:
        loss.append(f"no reference beacons on {frequency} MHz")
    elif longest > MAX_BEACON_GAP:
        loss.append(f"reference beacon gap of {longest:.6f} s at +{gap_start:.3f} s "
                    f"exceeded {MAX_BEACON_GAP:g} s ({len(beacons)} beacons)")
    if errors or loss:
        return ObservationWindow("ERROR", ", ".join(errors + loss), retryable=not errors)
    return ObservationWindow("PASS", f"no DUT WPS enrollee probes during the verified {frequency} MHz observation")


MONITOR: str = "wpsmon0"
MONITOR_PATH: Path = Path("/sys/class/net", MONITOR)
HOTSPOT_IP: str = "10.10.0.1"
FREQUENCIES: tuple[int, ...] = (*range(2412, 2473, 5), 2484)
UBUNTU_PACKAGES: dict[str, str] = {
    "nmcli": "network-manager", "iw": "iw", "ip": "iproute2", "stdbuf": "coreutils",
    "busybox": "busybox-static", "/usr/bin/python3": "python3-minimal",
    "dumpcap": "wireshark-common", "tshark": "tshark", "nmap": "nmap", "tcpdump": "tcpdump",
}


@dataclass(frozen=True)
class Station:
    name: str
    description: str
    frequencies: tuple[int, ...]


@dataclass(frozen=True)
class AccessPoint:
    bssid: str
    frequency: int
    ssid: str

    @property
    def channel(self) -> int:
        return 14 if self.frequency == 2484 else (self.frequency - 2407) // 5


def parse_scan(scan: str) -> list[AccessPoint]:
    points: list[AccessPoint] = []
    block: str
    for block in re.split(r"(?m)^BSS ", scan)[1:]:
        address: str = block[:17]
        channel: re.Match[str] | None = re.search(r"(?m)^\s*freq: (\d+)", block)
        name: re.Match[str] | None = re.search(r"(?m)^[ \t]*SSID: (.*)$", block)
        if channel and int(channel[1]) in FREQUENCIES:
            points.append(AccessPoint(mac(address), int(channel[1]), name[1] if name else ""))
    return points


def passive_frequencies(phy_info: str) -> tuple[int, ...]:
    """Keep every enabled 2.4 GHz channel, including passive-only channels."""
    bands: list[tuple[str, str]] = re.findall(r"(?m)^\s*\* (\d+) MHz \[\d+](.*)$", phy_info)
    return tuple(int(freq) for freq, flags in bands if int(freq) in FREQUENCIES and "disabled" not in flags)


@contextmanager
def scan_events(evidence: EvidenceLog) -> Iterator[IO[bytes]]:
    """Start a separate event listener before triggering the scan. Never log other network names."""
    command: list[str] = ["stdbuf", "-oL", "iw", "event", "-t"]
    evidence.write("RADIO COMMAND", command)
    process: subprocess.Popen[bytes] = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"},
    )
    try:
        if process.stdout is None:
            raise subprocess.SubprocessError("iw event has no output stream")
        yield process.stdout
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        evidence.write("RADIO EVENT LISTENER STOPPED", process.returncode)


def wait_for_scan(events: IO[bytes], interface: str, issued: float, timeout: int, evidence: EvidenceLog) -> None:
    """Accept only a fresh start/finish pair for the reserved station and the same radio."""
    pattern: re.Pattern[str] = re.compile(
        rf"^(\d+\.\d+): {re.escape(interface)} \(phy #(\d+)\): scan (started|finished|aborted)(?:$|:)"
    )
    deadline: float = time.monotonic() + timeout
    pending: bytes = b""
    started: float | None = None
    phy: str | None = None
    while True:
        remaining: float = deadline - time.monotonic()
        if remaining <= 0 or not select.select([events], [], [], remaining)[0]:
            stage: str = "start" if started is None else "completion"
            raise subprocess.TimeoutExpired(["iw", "event", stage], timeout)
        chunk: bytes = os.read(events.fileno(), 8192)
        if not chunk:
            raise subprocess.SubprocessError("iw event stopped before scan completion")
        pending += chunk
        line: bytes
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            match: re.Match[str] | None = pattern.match(line.decode("utf-8", errors="replace"))
            if not match or float(match[1]) < issued:
                continue
            timestamp: float = float(match[1])
            state: str = match[3]
            evidence.write("RADIO SCAN EVENT", {"interface": interface, "time": timestamp, "state": state})
            if state == "aborted":
                raise subprocess.SubprocessError("kernel aborted the passive scan")
            if state == "started" and started is None:
                started = timestamp
                phy = match[2]
            elif state == "finished" and started is not None and timestamp >= started and match[2] == phy:
                return
            else:
                raise subprocess.SubprocessError("ambiguous or incomplete scan event sequence")
        if len(pending) > 65536:
            raise subprocess.SubprocessError("oversized iw event record")


class HotspotUnavailable(InvalidSetup):
    """Discovery or association exhausted its retries without establishing a link."""


class HotspotClosed(HotspotUnavailable):
    """The reference AP was visible on consecutive scans without the expected setup AP."""


class BenchRadio:
    """Own one disconnected Linux station and temporarily switch it to passive observation."""

    def __init__(self, dut: DutConfig, directory: Path, evidence: EvidenceLog, report: Callable[[str], None]) -> None:
        self.dut: DutConfig = dut
        self.directory: Path = directory
        self.evidence: EvidenceLog = evidence
        self.report: Callable[[str], None] = report
        self.ssid: str = "Configure Ruuvi Gateway " + dut.gw_mac.replace(":", "")[-4:].upper()
        self.interface: str = ""
        self.scan_frequencies: tuple[int, ...] = ()
        self.cycle_between_scans: bool = False
        self.router: AccessPoint
        self.monitor_created: bool = False
        self.association_attempted: bool = False
        self.hotspot_bssid: str | None = None
        self.last_hotspot_frequency: int | None = None
        self.lease: str | None = None

    def command(self, *args: str, timeout: int = 10, stdout: int = subprocess.PIPE) -> str:
        command: list[str] = list(args)
        self.evidence.write("RADIO COMMAND", command)
        try:
            result: subprocess.CompletedProcess[str] = run_tool(command, timeout, stdout=stdout)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            error: subprocess.CalledProcessError | subprocess.TimeoutExpired
            self.evidence.write("RADIO ERROR", {"reason": str(error), "stderr": str(error.stderr)[-1500:]})
            raise
        self.evidence.write("RADIO RESULT", {"exit": result.returncode, "stderr": result.stderr[-1500:]})
        return result.stdout or ""

    def choose(self, kind: str, options: list[str], stream: TextIO) -> int:
        if len(options) == 1:
            return 0
        self.report(f"Available {kind} choices:")
        index: int
        description: str
        for index, description in enumerate(options, 1):
            self.report(f"  {index}. {description}")
        if not stream.isatty():
            raise InvalidSetup(f"Multiple choices for {kind}. Run in an interactive terminal to select one.")
        while True:
            self.report(f"Select {kind} [1-{len(options)}] or q to cancel:")
            answer: str = stream.readline()
            if not answer or answer.strip().lower() == "q":
                raise InvalidSetup(f"Cancelled {kind} selection")
            answer = answer.strip()
            if answer.isascii() and answer.isdecimal() and len(answer) <= len(str(len(options))):
                index = int(answer)
                if 1 <= index <= len(options):
                    return index - 1
            self.report("Enter one of the listed numbers.")

    def check_tools(self) -> None:
        """Check the executables visible to the runner, including the DHCP hook interpreter."""
        missing: dict[str, str] = {tool: package for tool, package in UBUNTU_PACKAGES.items()
                                   if not shutil.which(tool)}
        if "busybox" not in missing:
            try:
                if "udhcpc" not in self.command("busybox", "--list").splitlines():
                    missing["BusyBox udhcpc applet"] = UBUNTU_PACKAGES["busybox"]
            except (OSError, subprocess.SubprocessError):
                missing["working BusyBox with udhcpc"] = UBUNTU_PACKAGES["busybox"]
        if missing:
            packages: str = " ".join(sorted(set(missing.values())))
            raise InvalidSetup(
                f"Missing or unusable tools: {', '.join(missing)}. On Ubuntu, review and run:\n"
                f"  sudo apt update\n  sudo apt install {packages}\n"
                "Then rerun the test. Check sudo's PATH if a tool is already installed."
            )
        if MONITOR_PATH.exists():
            raise InvalidSetup(f"{MONITOR} already exists. Check iw dev and stop the session that owns it. "
                               "Leave the monitor interface creation to this runner.")
        # udhcpc executes the temporary lease hook directly, using its shebang.
        if os.statvfs(tempfile.gettempdir()).f_flag & os.ST_NOEXEC:
            raise InvalidSetup("The temporary directory is mounted noexec. Set TMPDIR for the sudo invocation "
                               "to a private, root-owned directory on a filesystem that permits the DHCP hook to run.")

    def check_host_network(self, address: str) -> list[Station]:
        """Inspect the current network without altering routes, connections or radio settings."""
        try:
            if self.command("nmcli", "networking").strip() != "enabled":
                raise InvalidSetup("NetworkManager networking is off. Run sudo nmcli networking on.")
            if self.command("nmcli", "radio", "wifi").strip() != "enabled":
                raise InvalidSetup("Wi-Fi is disabled. Check the hardware radio switch and run sudo nmcli radio wifi on.")
            devices: str = self.command("nmcli", "-t", "-e", "no", "-f", "DEVICE,TYPE,STATE", "device", "status")
        except (OSError, subprocess.SubprocessError) as error:
            error: OSError | subprocess.SubprocessError
            raise InvalidSetup("Cannot query NetworkManager. Check systemctl status NetworkManager and "
                               "run sudo systemctl start NetworkManager if it is stopped.") from error
        stations: dict[str, str] = dict(re.findall(r"(?m)^([a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}):wifi:(.*)$", devices))
        advice: str = ("Connect Ethernet to the lab LAN and check ip -4 addr and gw_hostname. "
                       "In a VM, bridge the guest adapter to wired Ethernet.")
        try:
            route: str = self.command("ip", "-4", "route", "get", address)
        except (OSError, subprocess.SubprocessError) as error:
            raise InvalidSetup(f"Cannot find an IPv4 route to {address}. {advice}") from error
        device: re.Match[str] | None = re.search(r"\bdev (\S+)", route)
        source: re.Match[str] | None = re.search(r"\bsrc (\S+)", route)
        if not device or not source or device[1] == "lo" or device[1] in stations or "linkdown" in route.split():
            raise InvalidSetup(f"Expected a wired IPv4 route to {address}. {advice}")
        self.evidence.write("HOST LAN ROUTE", {"interface": device[1], "source": source[1], "dut": address})
        if " via " in route:
            self.report(f"Route to {address} uses a gateway. Verify the DUT can send NTP to {source[1]} "
                        "on UDP/123. In a VM use bridged Ethernet.")
        return self.available_stations(stations)

    def available_stations(self, stations: dict[str, str]) -> list[Station]:
        candidates: list[Station] = []
        reasons: list[str] = []
        name: str
        state: str
        for name, state in stations.items():
            if state != "disconnected":
                if state == "unmanaged":
                    reasons.append(f"{name} is unmanaged. For the dedicated adapter, run sudo nmcli device set "
                                   f"{name} managed yes.")
                elif state.startswith("connected"):
                    reasons.append(f"{name} is connected. Disconnect only the spare adapter in NetworkManager.")
                else:
                    reasons.append(f"{name} is {state}. Check the driver, firmware and hardware radio switch.")
                continue
            try:
                info: str = self.command("iw", "dev", name, "info")
                phy: re.Match[str] | None = re.search(r"(?m)^\s*wiphy (\d+)$", info)
                if not phy or not re.search(r"(?m)^\s*type managed$", info):
                    reasons.append(f"Check iw dev and return {name} to managed station mode.")
                    continue
                modes: str = self.command("iw", "phy", "phy" + phy[1], "info")
            except (OSError, subprocess.SubprocessError):
                reasons.append(f"Cannot inspect {name} with iw. Check its Linux driver and firmware.")
                continue
            if not re.search(r"(?m)^\s*\* monitor$", modes):
                reasons.append(f"{name} lacks monitor mode. Use a driver and adapter with monitor support in iw list.")
                continue
            address: re.Match[str] | None = re.search(r"(?m)^\s*addr ([0-9a-fA-F:]{17})$", info)
            label: str = f"{name}  phy{phy[1]}" + (f"  {address[1]}" if address else "")
            candidates.append(Station(name, label, passive_frequencies(modes)))
        if not candidates:
            if not stations:
                reasons.append("Connect a spare USB adapter, use USB passthrough in a VM and verify the Linux "
                               "driver and firmware with iw dev.")
            raise InvalidSetup("No suitable Wi-Fi adapter. Check nmcli device status for wifi disconnected. "
                               + " ".join(reasons))
        return candidates

    def discover(self, candidates: list[Station], stream: TextIO | None = None) -> None:
        if stream is None:
            stream = sys.stdin
        descriptions: list[str] = [candidate.description for candidate in candidates]
        station: Station = candidates[self.choose("Wi-Fi adapter", descriptions, stream)]
        self.interface = station.name
        self.report(f"Using Wi-Fi adapter {self.interface}.")
        # Terse mode with escaping disabled preserves literal colons inside SSIDs.
        try:
            rows: str = self.command("nmcli", "-t", "-e", "no", "-f", "FREQ,BSSID,SIGNAL,SSID", "device", "wifi",
                                     "list", "ifname", self.interface, "--rescan", "yes", timeout=35)
        except (OSError, subprocess.SubprocessError) as error:
            error: OSError | subprocess.SubprocessError
            raise InvalidSetup(f"Cannot list access points on {self.interface}. Check nmcli device status, "
                               "the adapter driver and the Wi-Fi radio switch.") from error
        signals: dict[AccessPoint, int] = {}
        row: str
        for row in rows.splitlines():
            match: re.Match[str] | None = re.fullmatch(r"(\d+)(?: MHz)?:([0-9a-fA-F:]{17}):(\d+):(.*)", row)
            if match and int(match[1]) in FREQUENCIES and match[4] == self.dut.wifi_ssid:
                point: AccessPoint = AccessPoint(mac(match[2]), int(match[1]), match[4])
                signals[point] = int(match[3])
        if not signals:
            raise InvalidSetup("No visible 2.4 GHz access point matches wifi_ssid. Enable the lab router's "
                               "2.4 GHz network and set wifi_ssid in .env to its exact name without quotes.")
        points: list[AccessPoint] = list(signals)
        labels: list[str] = [f"{p.bssid}  Channel {p.channel}  {p.frequency} MHz  Signal {signals[p]}%" for p in points]
        self.router = points[self.choose("reference access point", labels, stream)]
        # Fall back to the adapter's default scan if iw did not list the selected channel.
        enabled: tuple[int, ...] = station.frequencies
        self.scan_frequencies = enabled if self.router.frequency in enabled else ()
        self.report(f"Using reference AP {self.router.bssid} on channel {self.router.channel} "
                    f"({self.router.frequency} MHz).")

    @contextmanager
    def dedicated(self) -> Iterator[None]:
        wifi: str = self.interface
        # An abstract Unix socket gives a host-wide lock even across different checkouts.
        lock: socket.socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as lock:
            try:
                lock.bind("\0ruuvi-cra-wps-" + wifi)
            except OSError as error:
                error: OSError
                raise InvalidSetup(f"Cannot reserve {wifi} for exclusive use") from error
            state: str = self.command("nmcli", "-g", "GENERAL.STATE", "device", "show", wifi).strip()
            auto: str = self.command("nmcli", "-g", "GENERAL.AUTOCONNECT", "device", "show", wifi).strip()
            if state != "30 (disconnected)" or auto not in ("yes", "no"):
                raise InvalidSetup(f"Start with {wifi} disconnected and managed by NetworkManager")
            cleanup: ExitStack
            with ExitStack() as cleanup:
                cleanup.callback(lambda: self.command("nmcli", "device", "set", wifi, "managed", "yes",
                                                      "autoconnect", auto))
                self.command("nmcli", "device", "set", wifi, "managed", "no")
                cleanup.callback(self.leave)
                cleanup.callback(self.remove_monitor)
                yield

    def remove_monitor(self) -> None:
        if self.monitor_created:
            self.command("iw", "dev", MONITOR, "del")
            self.monitor_created = False

    def leave(self) -> None:
        if self.lease:
            self.command("ip", "-4", "address", "del", self.lease + "/32", "peer", HOTSPOT_IP + "/32",
                         "dev", self.interface)
            self.lease = None
        self.command("ip", "link", "set", "dev", self.interface, "down")

    def monitor(self) -> None:
        self.leave()
        if not self.monitor_created:
            self.command("iw", "dev", self.interface, "interface", "add", MONITOR, "type", "monitor")
            self.monitor_created = True
        frequency: int = self.router.frequency
        self.report(f"Tuning {MONITOR} to {frequency} MHz.")
        attempt: int
        for attempt in range(6):
            try:
                self.command("ip", "link", "set", "dev", MONITOR, "up")
                if attempt:
                    # mac80211 may acknowledge a cached channel after leaving the setup AP.
                    with suppress(subprocess.SubprocessError):
                        self.command("iw", "dev", MONITOR, "set", "freq", "2437" if frequency == 2412 else "2412")
                self.command("iw", "dev", MONITOR, "set", "freq", str(frequency))
                verify_monitor(MONITOR, frequency)
                return
            except (ValueError, subprocess.SubprocessError) as error:
                error: ValueError | subprocess.SubprocessError
                self.evidence.write("MONITOR TUNING ERROR", str(error))
                if attempt == 5:
                    raise
                time.sleep(1)

    def scan(self, *, frequency: int | None = None) -> list[AccessPoint]:
        # Skip the slow 5 GHz sweep. The setup AP can move between 2.4 GHz channels.
        frequencies: tuple[int, ...] = (frequency,) if frequency is not None else self.scan_frequencies
        channels: tuple[str, ...] = ("freq", *map(str, frequencies)) if frequencies else ()
        timeout: int = 5 if frequency is not None else 18
        events: IO[bytes]
        try:
            with scan_events(self.evidence) as events:
                # NetworkManager teardown can lower the link between attempts.
                self.command("ip", "link", "set", "dev", self.interface, "up")
                issued: float = time.time()
                self.command("iw", "dev", self.interface, "scan", "trigger", *channels, "flush", "passive",
                             timeout=timeout)
                wait_for_scan(events, self.interface, issued, timeout, self.evidence)
        except subprocess.TimeoutExpired:
            if not self.cycle_between_scans:
                self.cycle_between_scans = True
                self.report(f"Passive scan timed out. Will cycle {self.interface} between scans for this run.")
            raise
        # Re-reading a completed scan is safe, but must never count as another observation.
        try:
            result: str = self.command("iw", "dev", self.interface, "scan", "dump", timeout=3)
        except subprocess.TimeoutExpired:
            self.report("Kernel scan finished. Reading the results timed out. Retrying the read once.")
            result = self.command("iw", "dev", self.interface, "scan", "dump", timeout=3)
        return parse_scan(result)

    def pause_before_rescan(self, seconds: int) -> None:
        # A second 'up' on an already active link does not restart it. Only cycle the
        # reserved station during discovery, before association or after leaving it.
        if self.cycle_between_scans:
            self.command("ip", "link", "set", "dev", self.interface, "down")
        time.sleep(seconds)

    def scan_error(self, error: subprocess.SubprocessError) -> str:
        if isinstance(error, subprocess.TimeoutExpired):
            operation: str = "passive scan trigger"
            if error.cmd[0] == "ip":
                operation = "link activation"
            elif error.cmd[1] == "event":
                operation = f"scan {error.cmd[2]} event"
            elif error.cmd[-1] == "dump":
                operation = "reading completed scan results"
            return f"{operation} on {self.interface} timed out after {error.timeout} seconds"
        if isinstance(error, subprocess.CalledProcessError) and error.returncode == (-errno.ENETDOWN & 0xff):
            return f"{self.interface} went down during the scan request (ENETDOWN)"
        return f"passive scan failed on {self.interface}: {error}"

    def closure_blocker(self, points: list[AccessPoint]) -> str | None:
        reference: int | None = next((p.frequency for p in points if p.bssid == self.router.bssid), None)
        hotspot: int | None = next((p.frequency for p in points
                                    if p.ssid == self.ssid or p.bssid == self.hotspot_bssid), None)
        reasons: list[str] = []
        if reference is None:
            reasons.append(f"reference AP missing on {self.router.frequency} MHz ({len(points)} 2.4 GHz APs seen)")
        elif reference != self.router.frequency:
            reasons.append(f"reference AP on {reference} MHz, expected {self.router.frequency} MHz")
        if hotspot is not None:
            reasons.append(f"setup hotspot visible on {hotspot} MHz")
        return ", ".join(reasons) or None

    def verify_closed(self) -> None:
        self.remove_monitor()
        self.leave()
        self.report("Checking for two scans with the reference AP visible and the setup hotspot closed.")
        deadline: float = time.monotonic() + 55
        failures: int = 0
        absent: int = 0
        status: str = "no scan completed"
        while time.monotonic() < deadline:
            try:
                points: list[AccessPoint] = self.scan()
            except subprocess.SubprocessError as error:
                error: subprocess.SubprocessError
                failures += 1
                absent = 0
                status = self.scan_error(error)
                if failures >= 4:
                    raise InvalidSetup(f"Four consecutive scan errors. Last result: {status}") from error
            else:
                failures = 0
                blocker: str | None = self.closure_blocker(points)
                absent = absent + 1 if blocker is None else 0
                if absent == 2:
                    return
                status = blocker or "reference AP visible and setup hotspot absent (1/2)"
            self.report(f"Hotspot check: {status}.")
            self.pause_before_rescan(1)
        raise InvalidSetup(f"Could not verify setup hotspot closure within 55 seconds. Last result: {status}")

    def dhcp(self) -> None:
        # Never accept DHCP routes, DNS, or a default lease script on the test host.
        temp: str
        with tempfile.TemporaryDirectory(prefix="ruuvi-lease-") as temp:
            hook: Path = Path(temp) / "on-lease"
            hook.write_text("#!/usr/bin/python3 -I\nimport os, sys\n"
                            "if sys.argv[1] == 'bound': print('LEASE=' + os.environ['ip'])\n", encoding="utf-8")
            hook.chmod(0o700)
            result: str = self.command("busybox", "udhcpc", "-f", "-n", "-q", "-t", "3", "-T", "2",
                                       "-i", self.interface, "-p", str(Path(temp) / "pid"), "-s", str(hook))
        lease: re.Match[str] | None = re.search(r"(?m)^LEASE=(10\.10\.0\.(\d{1,3}))$", result)
        if not lease or not 2 <= int(lease[2]) <= 254:
            raise InvalidSetup("Expected a setup hotspot DHCP lease between 10.10.0.2 and 10.10.0.254")
        self.command("ip", "-4", "address", "add", lease[1] + "/32", "peer", HOTSPOT_IP + "/32",
                     "dev", self.interface)
        self.lease = lease[1]

    def associate(self, point: AccessPoint) -> str | None:
        """Return a failure reason unless one link report confirms all three identifiers."""
        event: str = self.command("iw", "dev", self.interface, "connect", "-w", point.ssid,
                                  str(point.frequency), point.bssid, timeout=8)
        # iw can return a failed connection event on stdout with a zero exit status.
        if "failed to connect" in event.lower():
            status: re.Match[str] | None = re.search(r"status:\s*(\d+)", event)
            return "iw reported connection failure" + (f" (status {status[1]})" if status else "")

        pending: str = "not connected"
        attempt: int
        for attempt in range(5):
            if attempt:
                time.sleep(0.5)
            link: str = self.command("iw", "dev", self.interface, "link", timeout=2).rstrip("\r\n")
            if not link or link.lower().rstrip(".") == "not connected":
                pending = "not connected"
            else:
                # A different association must be dropped immediately. Do not log other SSIDs.
                if not link.lower().startswith(f"connected to {point.bssid} "):
                    return "BSSID mismatch or unrecognized link report"
                names: list[str] = re.findall(r"(?m)^[ \t]*SSID: (.*)$", link)
                frequencies: list[str] = re.findall(r"(?m)^[ \t]*freq: (.*)$", link)
                if names and names != [point.ssid]:
                    return "SSID mismatch"
                if frequencies and frequencies != [str(point.frequency)]:
                    return "frequency mismatch"
                if names and frequencies:
                    return None
                pending = "missing SSID" if not names else "missing frequency"
            self.evidence.write("RADIO LINK", {"attempt": attempt + 1, "state": pending})
        return pending

    def join(self, *, prefer_last_channel: bool = False, stop_if_closed: bool = False) -> None:
        self.association_attempted = False
        self.remove_monitor()
        self.leave()
        self.report(f"Searching for the gateway setup hotspot on {self.interface} using passive scans.")
        deadline: float = time.monotonic() + 65
        missing: int = 0
        failures: int = 0
        not_found: str = f"Could not locate the expected setup hotspot on {self.interface}"
        reason: str = not_found
        last_join_error: str | None = None
        next_frequency: int | None = self.last_hotspot_frequency if prefer_last_channel else None
        attempt: int
        for attempt in range(16):
            if time.monotonic() >= deadline:
                break
            # A miss on one channel cannot establish that the hotspot closed.
            frequency: int | None = next_frequency
            next_frequency = None
            if frequency is not None:
                self.report(f"Checking the setup hotspot on {frequency} MHz.")
            try:
                points: list[AccessPoint] = self.scan(frequency=frequency)
            except subprocess.SubprocessError as error:
                error: subprocess.SubprocessError
                missing = 0
                failures += 1
                reason = f"Setup hotspot discovery failed: {self.scan_error(error)}"
                if failures >= 4:
                    break
                self.report(reason)
                self.pause_before_rescan(1)
                continue
            failures = 0
            matches: list[AccessPoint] = [p for p in points if p.ssid == self.ssid
                                          and self.hotspot_bssid in (None, p.bssid)]
            if not matches:
                if frequency is not None:
                    self.report("Setup hotspot missing on its last channel. Checking all available 2.4 GHz channels.")
                    self.pause_before_rescan(1)
                    continue
                missing = missing + 1 if self.closure_blocker(points) is None else 0
                if stop_if_closed and missing >= 2:
                    raise HotspotClosed("Setup hotspot closed after DHCP.")
                reason = not_found
                self.pause_before_rescan(3)
                continue
            if len(matches) != 1:
                raise InvalidSetup("Ambiguous setup hotspot")
            point: AccessPoint = matches[0]
            missing = 0
            self.report(f"Joining {point.bssid} on {point.frequency} MHz.")
            reason = f"Setup hotspot association failed on {self.interface}"
            self.association_attempted = True
            try:
                problem: str | None = self.associate(point)
                if problem is None:
                    reason = f"Could not obtain or install a DHCP lease on {self.interface}"
                    self.dhcp()
                    self.hotspot_bssid = point.bssid
                    self.last_hotspot_frequency = point.frequency
                    self.report(f"Hotspot joined. DHCP assigned {self.lease} on {self.interface}.")
                    return
                reason = (f"Could not verify the setup hotspot association on {self.interface} "
                          f"at {point.frequency} MHz: {problem}")
            except subprocess.SubprocessError as error:
                reason = f"{reason}: {error}"
            # During recovery, give the channel we just observed one fresh check
            # before spending the rest of the search window on full sweeps.
            if prefer_last_channel and last_join_error is None:
                next_frequency = point.frequency
            last_join_error = reason
            self.report(reason)
            with suppress(subprocess.SubprocessError):
                self.command("iw", "dev", self.interface, "disconnect")
            self.pause_before_rescan(1)
        if missing >= 2:
            raise HotspotClosed("Setup hotspot is closed")
        if last_join_error and last_join_error != reason:
            reason = f"{reason}. Last join attempt: {last_join_error}"
        raise HotspotUnavailable(reason)

    def record(self, capture_filter: str, seconds: int, path: Path, *, append: bool = False) -> None:
        stream: BinaryIO
        with path.open("ab" if append else "wb") as stream:
            self.command("dumpcap", "-q", "-i", MONITOR, "-y", "IEEE802_11_RADIO", "-p", "-f", capture_filter,
                         "-a", f"duration:{seconds}", "-a", "filesize:12000", "-w", "-",
                         timeout=seconds + 15, stdout=stream.fileno())

    def record_control(self, station: str) -> None:
        """Return the adapter to setup as soon as the positive control is complete."""
        path: Path = self.directory / "wps-active.pcapng"
        capture_filter: str = (f"(type mgt subtype probe-req and wlan addr2 {station}) or "
                               f"({self.beacons})")
        self.record(capture_filter, CONTROL_SAMPLE_SECONDS, path)
        probes: int
        beacons: list[float]
        ambiguous: bool
        try:
            probes, beacons, ambiguous = inspect_frames(
                path, station, self.router.bssid, self.router.frequency, timeout=3,
            )
        except subprocess.TimeoutExpired:
            self.report("Early WPS check timed out. Continuing the positive control.")
        else:
            self.evidence.write("WPS CONTROL SAMPLE", {
                "seconds": CONTROL_SAMPLE_SECONDS, "enrollee_probes": probes,
                "reference_beacons": len(beacons), "ambiguous": ambiguous,
            })
            if ambiguous:
                raise InvalidSetup("Ambiguous frames in the WPS positive control")
            if probes and beacons:
                self.report("Captured gateway WPS probes and reference beacons. Rejoining setup now.")
                return
        # Append a complete PCAPNG section. Final validation checks both sections after recovery.
        remaining: int = CONTROL_MAX_SECONDS - CONTROL_SAMPLE_SECONDS
        self.report(f"Collecting {remaining} more seconds of WPS control evidence.")
        self.record(capture_filter, remaining, path, append=True)

    @property
    def beacons(self) -> str:
        return f"type mgt subtype beacon and wlan addr2 {self.router.bssid}"

    def router_state(self) -> str:
        sample: Path = self.directory / "router-sample.pcapng"
        self.record(self.beacons, 2, sample)
        selector: str = (f"wlan.bssid == {self.router.bssid} && radiotap.channel.freq == {self.router.frequency} "
                         "&& frame.cap_len == frame.len && !(_ws.malformed) && !(radiotap.flags.badfcs == 1)")
        result: str = self.command("tshark", "-n", "-r", str(sample), "-Y", selector, "-T", "fields",
                                   "-E", "separator=|", "-e", "frame.number", "-e", "wps.selected_registrar",
                                   "-e", "wps.device_password_id", timeout=30)
        rows: list[str] = result.splitlines()
        selected: bool = False
        row: str
        registrar: str
        password_id: str
        number: str
        for row in rows:
            number, registrar, password_id = row.split("|")
            if re.fullmatch(r"0x0*1|1", registrar) and re.fullmatch(r"0x0*4|4", password_id):
                return "pbc"
            if not number.isdigit() or not re.fullmatch(r"0x0+|0|", registrar):
                selected = True
        return "idle" if len(rows) >= 3 and not selected else "unknown"
