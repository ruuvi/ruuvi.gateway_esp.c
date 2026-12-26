"""Dedicated station selection and setup hotspot visits through the Ruuvi bench service."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, TextIO

import requests

from lib.bench_service import (
    INSTALL,
    AdapterChanged,
    AssociationFailed,
    BenchClient,
    BenchRadio,
    RadioCleanupError,
    RadioTarget,
    ScanInterrupted,
    bench_connection,
    open_radio,
    radio_target,
)
from lib.errors import InvalidSetup
from lib.evidence import EvidenceLog
from lib.models import DutConfig

SETTINGS: Path = Path(__file__).resolve().parents[3] / "integration_tests" / ".test_results" / "secrets.json"
FREQUENCIES: tuple[int, ...] = (*range(2412, 2473, 5), 2484)
SCAN_TIMEOUT_SECONDS: int = 25
# Allow the 5 s closure timer, one overlapping scan, two absences and 5 s for pacing.
CLOSURE_TIMEOUT_SECONDS: int = 5 + 3 * SCAN_TIMEOUT_SECONDS + 5


class IdentityMismatch(InvalidSetup):
    """Refuse further setup writes after an observed change of Gateway or adapter."""


def mac(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", value):
        raise IdentityMismatch("invalid 802.11 MAC address")
    if int(value[:2], 16) & 1 or value == "00:00:00:00:00:00":
        raise IdentityMismatch("a unicast 802.11 MAC address is required")
    return value.lower()


@dataclass(frozen=True)
class Station:
    name: str


@dataclass(frozen=True)
class AccessPoint:
    bssid: str
    frequency: int
    ssid: str

    @property
    def channel(self) -> int:
        return 14 if self.frequency == 2484 else (self.frequency - 2407) // 5


class HotspotUnavailable(InvalidSetup):
    """Discovery or association exhausted its retries without establishing a link."""


class HotspotClosed(HotspotUnavailable):
    """The reference AP was visible on consecutive scans without the expected setup AP."""


class ServiceStation:
    """Hold one service reservation at a time and keep the original LAN path across visits."""

    def __init__(self, dut: DutConfig, directory: Path, evidence: EvidenceLog, report: Callable[[str], None],
                 *, settings: Path = SETTINGS) -> None:
        self.settings: Path = settings
        self.dut: DutConfig = dut
        self.directory: Path = directory
        self.evidence: EvidenceLog = evidence
        self.report: Callable[[str], None] = report
        self.interface: str = ""
        self.router: AccessPoint
        self.association_attempted: bool = False
        self.hotspot_bssid: str | None = None
        self.last_hotspot_frequency: int | None = None
        self.lease: str | None = None
        self.stack: ExitStack = ExitStack()
        self.active: BenchRadio | None = None
        self.target: RadioTarget | None = None
        self.lan_source: str = ""
        self.station: str | None = None
        self.ethernet: str | None = None
        self.cleanup_failed: bool = False

    @staticmethod
    def check_tools() -> None:
        missing: list[str] = [tool for tool in ("nmcli", "ip") if not shutil.which(tool)]
        if missing:
            raise InvalidSetup("Missing local tools: " + ", ".join(missing))

    def command(self, *args: str, timeout: int = 10) -> str:
        self.evidence.write("RADIO COMMAND", list(args))
        result: subprocess.CompletedProcess[str] = subprocess.run(
            args, check=True, capture_output=True, encoding="utf-8", errors="replace",
            timeout=timeout, env={**os.environ, "LC_ALL": "C"},
        )
        return result.stdout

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

    def check_host_network(self, address: str) -> list[Station]:
        """Inspect the current network without altering routes, connections or radio settings."""
        try:
            if self.command("nmcli", "networking").strip() != "enabled":
                raise InvalidSetup("Ask the administrator to enable NetworkManager networking.")
            if self.command("nmcli", "radio", "wifi").strip() != "enabled":
                raise InvalidSetup("Wi-Fi is disabled. Check the hardware switch and NetworkManager settings.")
            devices: str = self.command("nmcli", "-t", "-e", "no", "-f", "DEVICE,TYPE,STATE", "device", "status")
        except (OSError, subprocess.SubprocessError) as error:
            error: OSError | subprocess.SubprocessError
            raise InvalidSetup("Cannot query NetworkManager. Check systemctl status NetworkManager.") from error
        stations: dict[str, str] = dict(re.findall(r"(?m)^([a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}):wifi:(.*)$", devices))

        self.target = radio_target(self.settings, self.dut)
        if self.target.address != address or self.target.route.interface in stations:
            raise InvalidSetup("Expected an independent wired route to the configured Gateway")
        self.evidence.write("HOST LAN ROUTE", self.target.route)
        adapter: str = self.target.adapter
        if stations.get(adapter) != "disconnected":
            raise InvalidSetup(f"Expected saved USB adapter {adapter} in disconnected state. {INSTALL}")
        return [Station(adapter)]

    def list_access_points(self) -> str:
        """Request a refresh on the selected adapter, then read NetworkManager's cache."""
        if self.target is None:
            raise InvalidSetup("Dedicated adapter has not been verified")
        client: BenchClient
        with bench_connection(assessment=self.dut.gw_mac) as client:
            suffix: str = self.dut.gw_mac.replace(":", "")[-4:].upper()
            try:
                if client.request("reserve", adapter=self.interface, suffix=suffix,
                                  ssid=self.dut.wifi_ssid or "") != self.interface:
                    raise InvalidSetup("Unexpected reference discovery adapter")
                self.target.check_adapter()
                client.confirm("refresh")
            finally:
                if client.terminal_error is None:
                    client.confirm("close")
        # Terse mode with escaping disabled preserves literal colons inside SSIDs.
        return self.command("nmcli", "-t", "-e", "no", "-f", "FREQ,BSSID,SIGNAL,SSID", "device", "wifi",
                            "list", "ifname", self.interface, "--rescan", "no", timeout=35)

    def discover(self, candidates: list[Station], stream: TextIO | None = None) -> None:
        if stream is None:
            stream = sys.stdin
        if len(candidates) != 1 or self.target is None or candidates[0].name != self.target.adapter:
            raise InvalidSetup("Expected the original dedicated USB adapter")
        station: Station = candidates[0]
        self.interface = station.name
        self.report(f"Using Wi-Fi adapter {self.interface}.")
        try:
            rows: str = self.list_access_points()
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
        self.report(f"Using reference AP {self.router.bssid} on channel {self.router.channel} "
                    f"({self.router.frequency} MHz).")

    def reserve(self) -> BenchRadio:
        if self.cleanup_failed:
            raise InvalidSetup("Previous radio restoration was not verified")
        if self.active is not None:
            return self.active
        if self.target is None or self.target.adapter != self.interface or not self.lan_source:
            raise InvalidSetup("Dedicated adapter has not been verified")
        try:
            self.target.check_adapter()
            active: BenchRadio = self.stack.enter_context(open_radio(
                self.settings, self.dut, self.lan_source, target=self.target,
                reference=(self.router.bssid, self.router.frequency),
            ))
        except (AdapterChanged, RadioCleanupError):
            # A failed takeover or reference check may unwind before __enter__ returns.
            self.cleanup_failed = True
            raise
        if active.adapter != self.interface or active.target != self.target:
            self.release()
            raise IdentityMismatch("Reserved station differs from selected USB adapter")
        self.active = active
        return active

    def release(self) -> None:
        reserved: bool = self.active is not None
        self.lease = None
        self.active = None
        try:
            self.stack.close()
        except (Exception, KeyboardInterrupt):
            self.cleanup_failed = True
            raise
        if reserved:
            self.report("Bench service confirmed USB adapter restoration and LAN route verification.")

    def prepare_recovery(self) -> None:
        """A failed radio operation may already have ended its session. Reacquire for Gateway recovery."""
        if self.active is not None and self.active.client.terminal_error is not None:
            self.release()

    @contextmanager
    def dedicated(self) -> Iterator[None]:
        try:
            yield
        finally:
            self.release()

    def bind(self, session: requests.Session) -> None:
        if self.active is None:
            raise InvalidSetup("No active radio reservation")
        self.active.bind(session)

    def leave(self) -> None:
        if self.active is not None and self.lease:
            self.active.leave()
        self.lease = None

    def verify_closed(self) -> None:
        """Require two consecutive full observations with the reference AP and no setup hotspot."""
        try:
            self.leave()
            self.report("Checking for two completed observations with the setup hotspot closed.")
            radio: BenchRadio = self.reserve()
            deadline: float = time.monotonic() + CLOSURE_TIMEOUT_SECONDS
            absent: int = 0
            while True:
                remaining: float = deadline - time.monotonic()
                if remaining < 0.001:
                    break
                try:
                    # The service also verifies the pinned reference on every full observation.
                    found: str | None = radio.scan(min(SCAN_TIMEOUT_SECONDS, remaining))
                except ScanInterrupted:
                    absent = 0
                else:
                    absent = absent + 1 if found is None else 0
                remaining = deadline - time.monotonic()
                if remaining < 0:
                    break
                if absent == 2:
                    return
                time.sleep(min(1, remaining))
            raise InvalidSetup(f"Could not verify setup hotspot closure within {CLOSURE_TIMEOUT_SECONDS} seconds")
        finally:
            self.release()

    def join(self, *, prefer_last_channel: bool = False, stop_if_closed: bool = False) -> None:
        """Reacquire the same Gateway, allowing for a channel change during setup."""
        self.association_attempted = False
        self.leave()
        deadline: float = time.monotonic() + 65
        missing: int = 0
        channel: int | None = self.last_hotspot_frequency if prefer_last_channel else None
        reason: str = "Could not locate the expected setup hotspot"
        _attempt: int
        for _attempt in range(16):
            if time.monotonic() >= deadline:
                break
            radio: BenchRadio = self.reserve()
            remaining: float = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                bssid: str | None = radio.scan(min(SCAN_TIMEOUT_SECONDS, remaining), channel=channel)
            except ScanInterrupted as error:
                error: ScanInterrupted
                reason = str(error)
                missing = 0
                channel = None
                time.sleep(1)
                continue
            if bssid is None:
                if channel is None:
                    missing += 1
                channel = None
                if stop_if_closed and missing >= 2:
                    raise HotspotClosed("Setup hotspot closed after DHCP")
                time.sleep(1)
                continue
            if radio.frequency not in FREQUENCIES or self.hotspot_bssid not in (None, bssid):
                raise IdentityMismatch("Missing channel or changed setup BSSID")
            missing = 0
            self.hotspot_bssid = bssid
            self.association_attempted = True
            try:
                radio.join()
            except AssociationFailed as failure:
                failure: AssociationFailed
                # Only an acknowledged rejection permits another visit after verified cleanup.
                self.release()
                reason = str(failure)
                channel = None
                time.sleep(1)
                continue
            if not radio.lease:
                raise InvalidSetup("Missing scoped DHCP lease")
            self.lease = radio.lease
            self.last_hotspot_frequency = radio.frequency
            self.report(f"Hotspot joined on {self.interface} at {radio.frequency} MHz.")
            return
        if missing >= 2:
            raise HotspotClosed("Setup hotspot is closed")
        raise HotspotUnavailable(reason)
