"""Linux station checks for the installer and radio operations for the installed service."""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from ipaddress import IPv4Network
from pathlib import Path

from configure_evidence import INTERFACE, MAC, Missing, require

SETUP_IP = "10.10.0.1"
SETUP_NET = IPv4Network("10.10.0.0/24")


def command(*args: str, timeout: float = 5) -> str:
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=timeout,
                            env={**os.environ, "LC_ALL": "C"})
    return result.stdout.decode("utf-8", "replace")


@dataclass(frozen=True)
class RadioConfig:
    adapter: str
    hotspot: str
    ssid: str


@dataclass(frozen=True)
class AccessPoint:
    bssid: str
    frequency: str


class ScanFailure(Missing):
    """A failed radio observation can be retried, but cannot establish hotspot absence."""


# Linux UAPI from netlink.h, genetlink.h and nl80211.h. The kernel assigns
# the nl80211 family and scan multicast group IDs dynamically.
NETLINK_GENERIC = 16
SOL_NETLINK = 270
NETLINK_ADD_MEMBERSHIP = 1
GENL_ID_CTRL = 16
CTRL_CMD_GETFAMILY = 3
CTRL_ATTR_FAMILY_ID = 1
CTRL_ATTR_FAMILY_NAME = 2
CTRL_ATTR_MCAST_GROUPS = 7
CTRL_ATTR_MCAST_GRP_NAME = 1
CTRL_ATTR_MCAST_GRP_ID = 2
NL80211_CMD_TRIGGER_SCAN = 33
NL80211_CMD_NEW_SCAN_RESULTS = 34
NL80211_CMD_SCAN_ABORTED = 35
NL80211_ATTR_WIPHY = 1
NL80211_ATTR_IFINDEX = 3


def _attributes(data: bytes) -> dict[int, bytes]:
    """Decode 4-byte-aligned Netlink attributes, stripping the type flag bits."""
    fields = {}
    while data:
        if len(data) < 4:
            raise ScanFailure("incomplete scan notification")
        size, kind = struct.unpack_from("=HH", data)
        if size < 4 or size > len(data):
            raise ScanFailure("invalid scan notification")
        fields[kind & 0x3fff] = data[4:size]
        data = data[(size + 3) & ~3:]
    return fields


def _notification(events: socket.socket, deadline: float, stage: str) -> tuple[int, int, dict[int, bytes]]:
    """Receive one Generic Netlink controller reply or kernel multicast notification."""
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout
        events.settimeout(remaining)
        data, _, flags, (sender, _) = events.recvmsg(65536)
    except socket.timeout as error:
        raise ScanFailure(f"timed out waiting for the scan {stage}") from error
    except OSError as error:
        raise ScanFailure(f"could not receive the scan {stage}") from error
    # Both messages have a 16-byte nlmsghdr followed by a 4-byte genlmsghdr.
    if sender != 0 or flags & socket.MSG_TRUNC or len(data) < 20:
        raise ScanFailure("invalid scan notification")
    length, family = struct.unpack_from("=IH", data)
    if length != len(data) or family < GENL_ID_CTRL:
        raise ScanFailure("unexpected Netlink reply from the scan listener")
    return family, data[16], _attributes(data[20:])


@contextmanager
def scan_events(deadline: float) -> Iterator[tuple[socket.socket, int]]:
    """Subscribe synchronously on a fresh socket so no earlier scan can be queued."""
    with ExitStack() as stack:
        try:
            events = stack.enter_context(socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_GENERIC))
            # Request only the nl80211 family on this private, as yet unsubscribed socket.
            name = b"nl80211\0"
            query = struct.pack("=BBHHH", CTRL_CMD_GETFAMILY, 1, 0, 4 + len(name), CTRL_ATTR_FAMILY_NAME) + name
            header = struct.pack("=IHHII", 16 + len(query), GENL_ID_CTRL, 1, 1, 0)
            events.sendto(header + query, (0, 0))
            kind, _, fields = _notification(events, min(deadline, time.monotonic() + 2), "listener")
            if kind != GENL_ID_CTRL or fields[CTRL_ATTR_FAMILY_NAME] != name:
                raise ScanFailure("unexpected scan listener family")
            family, = struct.unpack("=H", fields[CTRL_ATTR_FAMILY_ID])
            for entry in _attributes(fields[CTRL_ATTR_MCAST_GROUPS]).values():
                group = _attributes(entry)
                if group[CTRL_ATTR_MCAST_GRP_NAME] == b"scan\0":
                    group_id, = struct.unpack("=I", group[CTRL_ATTR_MCAST_GRP_ID])
                    events.setsockopt(SOL_NETLINK, NETLINK_ADD_MEMBERSHIP, group_id)
                    break
            else:
                raise ScanFailure("nl80211 scan multicast group unavailable")
        except (OSError, KeyError, struct.error, OverflowError) as error:
            raise ScanFailure("could not subscribe to nl80211 scan events") from error
        yield events, family


def wait_for_scan(events: socket.socket, family: int, ifindex: int, deadline: float) -> None:
    """Require start and completion on the reserved station and the same radio."""
    started = None
    while True:
        stage = "start event" if started is None else "completion event"
        kind, command_id, fields = _notification(events, deadline, stage)
        if kind != family or fields.get(NL80211_ATTR_IFINDEX) != struct.pack("=I", ifindex):
            continue
        phy = fields.get(NL80211_ATTR_WIPHY)
        if command_id == NL80211_CMD_SCAN_ABORTED:
            raise ScanFailure("kernel aborted the passive scan")
        if command_id not in (NL80211_CMD_TRIGGER_SCAN, NL80211_CMD_NEW_SCAN_RESULTS):
            continue
        if phy is None or len(phy) != 4:
            raise ScanFailure("missing radio in scan notification")
        if command_id == NL80211_CMD_TRIGGER_SCAN and started is None:
            started = phy
        elif command_id == NL80211_CMD_NEW_SCAN_RESULTS and started == phy:
            return
        else:
            raise ScanFailure("ambiguous or incomplete scan events")


def adapter_exists(name: str) -> bool:
    return bool(INTERFACE.fullmatch(name) and (Path("/sys/class/net") / name).exists())


def station_frequencies(name: str) -> list[str]:
    """Validate only the requested adapter. Never substitute another interface."""
    require(INTERFACE.fullmatch(name), "invalid Wi-Fi adapter name")
    rows = command("nmcli", "-t", "-e", "no", "-f", "DEVICE,TYPE,STATE", "device", "status")
    require(f"{name}:wifi:disconnected" in rows.splitlines(), "expected a disconnected Wi-Fi adapter")
    device = (Path("/sys/class/net") / name / "device").resolve()
    require(any(re.fullmatch(r"usb\d+", part) for part in device.parts), "expected a USB adapter")
    info = command("iw", "dev", name, "info")
    phy = re.search(r"(?m)^\s*wiphy (\d+)$", info)
    if not phy or not re.search(r"(?m)^\s*type managed$", info):
        raise Missing("expected a managed station")
    radios = re.split(r"(?m)^phy#", command("iw", "dev"))
    peers = [r for r in radios if r.startswith(phy[1] + "\n")]
    require(len(peers) == 1 and re.findall(r"(?m)^\s*Interface (\S+)", peers[0]) == [name],
            "USB adapter must have a dedicated radio")
    bands = command("iw", "phy", "phy" + phy[1], "info")
    frequencies = [f for f, flags in re.findall(r"(?m)^\s*\* (\d+)(?:\.0)? MHz \[\d+](.*)$", bands)
                   if 2412 <= int(f) <= 2484 and "disabled" not in flags]
    require(frequencies, "adapter has no enabled 2.4 GHz channels")
    require(command("nmcli", "radio", "wifi").strip() == "enabled", "Wi-Fi radio disabled in NetworkManager")
    return frequencies


def find_reference_ap(text: str, ssid: str) -> str:
    """Pin one unique reference radio from the initial scan. scan_result also checks freshness."""
    matches = []
    for block in re.split(r"(?m)^BSS ", text)[1:]:
        freq = re.search(r"(?m)^[ \t]*freq: (\d+)(?:\.0)?$", block)
        if freq and 2412 <= int(freq[1]) <= 2484 and re.findall(r"(?m)^[ \t]*SSID: (.*)$", block) == [ssid]:
            matches.append(block[:17].lower())
    require(matches, "no 2.4 GHz reference AP found. Check wifi_ssid and the lab router.")
    require(len(matches) == 1, "multiple lab APs match wifi_ssid. Use a unique 2.4 GHz lab SSID.")
    return matches[0]


def scan_result(text: str, elapsed: float, cfg: RadioConfig, reference_mac: str,
                previous_bssid: str | None = None, *, reference_frequency: str | None = None,
                channel: str | None = None) -> AccessPoint | None:
    """Only accept fresh entries from this completed, flushed 2.4 GHz scan."""
    require("scan aborted" not in text.lower(), "scan aborted")
    reference = []
    matches = []
    for block in re.split(r"(?m)^BSS ", text)[1:]:
        bssid = block[:17].lower()
        names = re.findall(r"(?m)^[ \t]*SSID: (.*)$", block)
        require(bssid != previous_bssid or names == [cfg.hotspot], "setup BSSID still visible with another SSID")
        if bssid != reference_mac and cfg.hotspot not in names:
            continue
        freq = re.search(r"(?m)^[ \t]*freq: (\d+)(?:\.0)?$", block)
        seen = re.search(r"(?m)^[ \t]*last seen: (\d+) ms ago", block)
        if not MAC.fullmatch(bssid) or len(names) != 1 or not freq or not 2412 <= int(freq[1]) <= 2484:
            raise Missing("ambiguous 2.4 GHz scan entry")
        require(seen and int(seen[1]) <= 1000 * elapsed + 100, "stale scan entry")
        if bssid == reference_mac:
            require(names == [cfg.ssid], "reference AP identity changed")
            require(reference_frequency is None or freq[1] == reference_frequency, "reference AP channel changed")
            reference.append(bssid)
        else:
            matches.append(AccessPoint(bssid, freq[1]))
    require(len(matches) <= 1, "duplicate setup SSID")
    if reference_frequency is not None and channel is None and not reference:
        raise ScanFailure("selected reference AP missing from completed scan")
    require(len(reference) == 1 or (channel is not None and not reference), "missing or ambiguous reference AP")
    # The station may have disconnected since the last visit. A targeted scan can
    # contain an off-channel entry. Never join it or count it as evidence of absence.
    if channel is not None and matches and matches[0].frequency != channel:
        raise ScanFailure(f"off-channel setup entry (requested {channel} MHz, observed {matches[0].frequency} MHz). "
                          "A fresh full 2.4 GHz scan is required")
    return matches[0] if matches else None


def validate_routes(routes: list, adapter: str) -> None:
    for route in routes:
        require(route.get("dev") != adapter and all(hop.get("dev") != adapter for hop in route.get("nexthops", [])),
                "USB adapter already has a route")
        dest = route.get("dst", "default")
        if dest != "default":
            require(not IPv4Network(dest, strict=False).overlaps(SETUP_NET), "existing route overlaps setup network")


def stop_dhcp(process: subprocess.Popen) -> None:
    try:
        require(process.poll() is None, "DHCP client exited before release")
        process.terminate()  # udhcpc -R sends DHCPRELEASE on SIGTERM
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
            raise Missing("DHCP release timed out")
        require(process.returncode == 0, "DHCP release unconfirmed")
    finally:
        if process.stdout is not None:
            process.stdout.close()


class Resources:
    """Attempt every independent cleanup and retain failures for the caller."""

    def __init__(self):
        self.resources = ExitStack()
        self.cleanup_errors = []

    def cleanup(self, name: str, fn: Callable[[], object]) -> None:
        # Attempt the remaining independent restorations even if one fails.
        try:
            fn()
        except (OSError, ValueError, Missing, subprocess.SubprocessError, RuntimeError, KeyboardInterrupt):
            self.cleanup_errors.append(name)

    def close(self) -> list:
        self.resources.close()
        return self.cleanup_errors


class Radio(Resources):
    def __init__(self, cfg: RadioConfig, log: Callable[[str], None]):
        super().__init__()
        self.cfg = cfg
        self.log = log
        self.wifi = cfg.adapter
        self.ifindex = None
        self.connection = ExitStack()
        self.lease = None
        self.dhcp = None
        self.frequencies = []
        self.reference_mac = None
        self.reference_frequency = None
        self.hotspot_bssid = None
        self.cycle_between_scans = False

    def check_lease(self) -> None:
        require(self.lease and self.dhcp.poll() is None, "setup DHCP lease unavailable")

    def nm(self, field: str) -> str:
        return command("nmcli", "-g", "GENERAL." + field, "device", "show", self.wifi).strip()

    def link_up(self) -> bool:
        link, = json.loads(command("ip", "-j", "link", "show", "dev", self.wifi))
        require("master" not in link, "adapter is part of another interface")
        return "UP" in link["flags"]

    def routing(self) -> list:
        routes = json.loads(command("ip", "-j", "-4", "route", "show", "table", "all"))
        validate_routes(routes, self.wifi)
        addresses = json.loads(command("ip", "-j", "address", "show", "dev", self.wifi))
        require(len(addresses) == 1 and all(a.get("scope") == "link" and a.get("family") == "inet6"
                                          for a in addresses[0]["addr_info"]), "USB adapter has an address")
        require(not command("ip", "-6", "route", "show", "default", "dev", self.wifi).strip(),
                "USB adapter has an IPv6 default route")
        return [route for route in routes if route.get("dst") == "default"]

    def check_device(self) -> None:
        require(self.ifindex is not None and socket.if_nametoindex(self.wifi) == self.ifindex,
                "reserved USB station changed")

    def change(self, *args: str, timeout: float = 5) -> str:
        self.check_device()
        return command(*args, timeout=timeout)

    def management_restored(self, auto: str) -> bool:
        self.check_device()
        try:
            return self.nm("STATE") == "30 (disconnected)" and self.nm("AUTOCONNECT") == auto
        except subprocess.TimeoutExpired:
            return False

    def restore(self, auto: str, up: bool, defaults: list) -> None:
        for attempt in range(3):
            try:
                self.change("nmcli", "device", "set", self.wifi, "managed", "yes", "autoconnect", auto)
                break
            except subprocess.TimeoutExpired:
                # NetworkManager may have applied the settings before nmcli timed out.
                if self.management_restored(auto):
                    break
                if attempt == 2:
                    raise
                time.sleep(0.25)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.management_restored(auto) and self.link_up() == up:
                break
            time.sleep(0.25)
        else:
            raise Missing("NetworkManager state not restored")
        require(self.routing() == defaults, "host routing changed")

    def check_wifi(self) -> None:
        try:
            self.ifindex = socket.if_nametoindex(self.wifi)
        except OSError as error:
            raise Missing("saved wifi_adapter is absent. Reconnect it or run sudo ./ruuvi-bench-service install") from error
        self.frequencies = station_frequencies(self.wifi)
        self.routing()
        self.log(f"Found spare USB Wi-Fi station {self.wifi} with 2.4 GHz support.")

    @staticmethod
    def check_privileges() -> None:
        require(os.geteuid() == 0, "radio operations require the privileged bench service")
        capabilities = re.search(r"(?m)^CapEff:\s*([0-9a-f]+)", Path("/proc/self/status").read_text())
        require(capabilities and int(capabilities[1], 16) & 0x3000 == 0x3000, "missing NET_ADMIN or NET_RAW")

    @staticmethod
    def check_tools() -> None:
        missing = [name for name in ("iw", "ip", "nmcli", "busybox") if not shutil.which(name)]
        require(not missing, "missing Linux tools - " + ", ".join(missing))
        require("udhcpc" in command("busybox", "--list").splitlines(), "BusyBox lacks udhcpc")
        require(not os.statvfs(tempfile.gettempdir()).f_flag & os.ST_NOEXEC, "DHCP hook needs executable temp storage")

    def reserve_adapter(self) -> None:
        lock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.resources.callback(self.cleanup, "adapter lock", lock.close)
        # Cooperate with BenchRadio, even when the other runner is in a different checkout.
        try:
            lock.bind("\0ruuvi-cra-wps-" + self.wifi)
        except OSError as error:
            raise Missing("USB station reservation unavailable") from error
        self.check_device()
        self.check_station()

    def check_station(self) -> str:
        auto = self.nm("AUTOCONNECT")
        require(auto in ("yes", "no") and self.nm("STATE") == "30 (disconnected)"
                and command("iw", "dev", self.wifi, "link").strip() == "Not connected.",
                "expected a disconnected NetworkManager station")
        return auto

    def take_adapter(self) -> None:
        defaults, up, auto = self.routing(), self.link_up(), self.check_station()
        self.resources.callback(self.cleanup, "NetworkManager or routing", partial(self.restore, auto, up, defaults))
        link = partial(self.change, "ip", "link", "set", "dev", self.wifi, "up" if up else "down")
        self.resources.callback(self.cleanup, "link state", link)
        self.resources.callback(self.cleanup, "disconnect", self.leave)
        self.change("nmcli", "device", "set", self.wifi, "managed", "no")
        require(self.nm("STATE") == "10 (unmanaged)", "NetworkManager did not release the station")
        self.routing()

    def read_completed_scan(self, deadline: float) -> str:
        remaining = deadline - time.monotonic()
        require(remaining > 0, "USB Wi-Fi scan read deadline expired")
        return command("iw", "dev", self.wifi, "scan", "dump", timeout=min(3, remaining))

    def scan(self, deadline: float, *, channel: str | None = None) -> AccessPoint | None:
        """One fresh observation. Never use a cached dump after a failed trigger or missed event."""
        require(self.wifi and not self.lease and not self.cleanup_errors,
                "scan requires the spare USB station without an active lease")
        require(channel is None or (self.reference_frequency and channel in self.frequencies),
                "invalid recovery channel")
        frequencies = self.frequencies if channel is None else [channel]
        self.log(f"Starting passive 2.4 GHz scan on {self.wifi} (up to 18 seconds).")
        scan_pending = False
        step = "checking the reserved station"
        try:
            require(self.nm("STATE") == "10 (unmanaged)", "USB Wi-Fi station is no longer reserved")
            if self.cycle_between_scans:
                # Some USB drivers complete just one scan per link activation.
                self.routing()
                step = "lowering the USB Wi-Fi link"
                self.change("ip", "link", "set", "dev", self.wifi, "down")
                time.sleep(1)
            step = "bringing up the USB Wi-Fi link"
            self.change("ip", "link", "set", "dev", self.wifi, "up")
            with scan_events(deadline) as (events, family):
                step = "triggering the passive scan"
                start = time.monotonic()
                scan_deadline = min(deadline, start + (18 if channel is None else 5))
                require(scan_deadline > start, "USB Wi-Fi scan deadline expired")
                scan_pending = True
                self.change("iw", "dev", self.wifi, "scan", "trigger", "freq", *frequencies,
                            "flush", "passive", timeout=scan_deadline - start)
                step = "waiting for scan events"
                wait_for_scan(events, family, self.ifindex, scan_deadline)
                scan_pending = False
            step = "reading the completed scan"
            try:
                raw = self.read_completed_scan(deadline)
            except subprocess.TimeoutExpired:
                self.log("Reading the completed scan timed out. Retrying the same read once.")
                raw = self.read_completed_scan(deadline)
        except (ScanFailure, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            if scan_pending and not self.cycle_between_scans:
                self.cycle_between_scans = True
                self.log(f"Will bring only {self.wifi} down and back up before subsequent scans.")
            if isinstance(error, ScanFailure):
                raise
            if isinstance(error, subprocess.TimeoutExpired):
                raise ScanFailure(f"timed out after {error.timeout:g}s while {step}") from error
            raise ScanFailure(f"command exited with status {error.returncode} while {step}") from error
        finished = time.monotonic()
        require(finished < deadline, "USB Wi-Fi scan finished too late")
        if self.reference_mac is None:
            self.reference_mac = find_reference_ap(raw, self.cfg.ssid)
            self.log("Selected the unique 2.4 GHz reference AP matching wifi_ssid.")
        return scan_result(raw, finished - start, self.cfg, self.reference_mac, self.hotspot_bssid,
                           reference_frequency=self.reference_frequency, channel=channel)

    def drop_address(self) -> None:
        if self.lease:
            self.change("ip", "-4", "address", "del", self.lease + "/32", "peer", SETUP_IP + "/32", "dev", self.wifi)

    def join(self, point: AccessPoint) -> None:
        require(self.nm("STATE") == "10 (unmanaged)" and point.frequency in self.frequencies
                and MAC.fullmatch(point.bssid) and not int(point.bssid[:2], 16) & 1,
                "invalid setup association or station state")
        self.routing()
        self.hotspot_bssid = point.bssid
        disconnect = partial(self.change, "iw", "dev", self.wifi, "disconnect")
        self.connection.callback(self.cleanup, "disassociation", disconnect)
        try:
            event = self.change("iw", "dev", self.wifi, "connect", "-w", self.cfg.hotspot,
                                point.frequency, point.bssid, timeout=8)
            require("failed to connect" not in event.lower(), "association not verified")
            for attempt in range(5):
                if attempt:
                    time.sleep(0.5)
                link = command("iw", "dev", self.wifi, "link", timeout=2).rstrip("\r\n")
                if not link or link.lower().rstrip(".") == "not connected":
                    continue
                names = re.findall(r"(?m)^[ \t]*SSID: (.*)$", link)
                frequencies = re.findall(r"(?m)^[ \t]*freq: (.*)$", link)
                require(link.lower().startswith("connected to " + point.bssid + " ")
                        and (not names or names == [self.cfg.hotspot])
                        and (not frequencies or frequencies == [point.frequency]), "association not verified")
                if names and frequencies:
                    break
            else:
                raise Missing("association not verified")
        except subprocess.SubprocessError as error:
            raise Missing("association not verified") from error

        # Ignore DHCP DNS, routes and scripts. Keep the client alive solely to release this lease.
        temp = self.connection.enter_context(tempfile.TemporaryDirectory(prefix="ruuvi-lease-"))
        hook = Path(temp) / "lease"
        hook.write_text('#!/bin/sh\nif [ "$1" = bound ]; then printf "LEASE=%s\\n" "$ip"; fi\n')
        hook.chmod(0o700)
        self.connection.callback(self.cleanup, "lease address", self.drop_address)
        self.check_device()
        self.dhcp = subprocess.Popen(
            ["busybox", "udhcpc", "-f", "-R", "-n", "-t", "3", "-T", "2", "-i", self.wifi,
             "-p", str(Path(temp) / "pid"), "-s", str(hook)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        self.connection.callback(self.cleanup, "DHCP release", partial(stop_dhcp, self.dhcp))
        stream = self.dhcp.stdout
        if stream is None:
            raise Missing("missing DHCP output stream")
        deadline = time.monotonic() + 10
        output = b""
        while time.monotonic() < deadline:
            ready, _, _ = select.select([stream], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            data = os.read(stream.fileno(), 4096)
            if not data:
                break
            output += data
            match = re.search(rb"(?m)^LEASE=(10\.10\.0\.(\d{1,3}))\n", output)
            if match:
                require(2 <= int(match[2]) <= 254, "invalid setup lease")
                self.lease = match[1].decode("ascii")
                break
        require(self.lease and time.monotonic() <= deadline, "missing or late setup lease")
        peer = (self.lease + "/32", "peer", SETUP_IP + "/32", "dev", self.wifi)
        self.change("ip", "-4", "address", "add", *peer)
        route, = json.loads(command("ip", "-j", "-4", "route", "get", SETUP_IP))
        require(route.get("dev") == self.wifi and route.get("prefsrc") == self.lease, "unscoped setup route")

    def leave(self) -> bool:
        self.connection.close()
        self.lease = None
        return not self.cleanup_errors
