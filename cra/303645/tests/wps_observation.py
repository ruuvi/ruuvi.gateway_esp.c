"""Passive, channel-scoped WPS observation for test 5.6-1-2 c."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from lib.evidence import EvidenceLog
from lib.models import DutConfig

WINDOW_SECONDS: int = 120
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


def run_tool(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, "LC_ALL": "C"})


def inspect_frames(path: Path, station: str, bssid: str, frequency: int) -> tuple[int, list[float], bool]:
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
    result: subprocess.CompletedProcess[str] = run_tool(command, 30)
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
            beacons.append(float(timestamp))
        elif sender.lower() == station and (request or password_id or "0x04" in ie_types.split(",")):
            if request and password_id and int(request, 0) == 1 and int(password_id, 0) == 4:
                probes += 1
            else:
                ambiguous = True
    return probes, beacons, ambiguous


def verify_monitor(interface: str, frequency: int) -> None:
    status: str = run_tool(["iw", "dev", interface, "info"], 5).stdout
    if (not re.search(r"(?m)^\s*type monitor\s*$", status)
            or not re.search(rf"(?m)^\s*channel \d+ \({frequency} MHz\)", status)):
        raise ValueError("expected a preconfigured monitor interface on the specified frequency")


def observe_wps(settings: Path, dut: DutConfig, firmware: str, evidence: EvidenceLog,
                last_config_read: float) -> tuple[str, str]:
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
    # A GET of ruuvi.json arms the v1.17.7 60-second configuration-mode timer.
    quiet_remaining: float = last_config_read + 65 - time.monotonic()
    if quiet_remaining > 0:
        time.sleep(quiet_remaining)
    verify_monitor(interface, frequency)
    capture_filter: str = (f"(type mgt subtype probe-req and wlan addr2 {station}) or "
                           f"(type mgt subtype beacon and wlan addr2 {reference})")
    with tempfile.NamedTemporaryFile(dir=evidence.path.parent, prefix=evidence.path.stem + "_wps_",
                                     suffix=".pcapng", delete=False) as file:
        artifact: Path = Path(file.name)
    evidence.write("WPS CAPTURE ARTIFACT", str(artifact))
    command: list[str] = ["dumpcap", "-i", interface, "-y", "IEEE802_11_RADIO", "-p", "-f", capture_filter,
                          "-a", f"duration:{WINDOW_SECONDS}", "-a", "filesize:15000", "-w", str(artifact)]
    start: float = time.time()
    captured: subprocess.CompletedProcess[str] = run_tool(command, WINDOW_SECONDS + 15)
    end: float = time.time()
    checksum = capture_hash(artifact)
    probes, beacons, ambiguous = inspect_frames(artifact, station, reference, frequency)
    stats: re.Match[str] | None = re.search(
        rf"Packets received/dropped on interface '{re.escape(interface)}':\s*(\d+)/(\d+)\b", captured.stderr)
    drops: int | None = int(stats[2]) if stats else None
    times: list[float] = [start, *beacons, end]
    gaps: list[float] = [right - left for left, right in zip(times, times[1:])]
    evidence.write("WPS INITIALIZED OBSERVATION", {"artifact": str(artifact), "sha256": checksum,
                   "start_epoch_utc": start, "end_epoch_utc": end, "frequency_mhz": frequency, "station": station,
                   "enrollee_probes": probes, "beacons": len(beacons), "max_beacon_gap_s": max(gaps),
                   "dropped": drops, "ambiguous_frames": ambiguous})
    if probes:
        return "FAIL", f"{probes} DUT WPS push-button enrollee probe(s) on {frequency} MHz"
    verify_monitor(interface, frequency)
    if (ambiguous or drops != 0 or not beacons or end - start < WINDOW_SECONDS - 1
            or min(gaps) < 0 or max(gaps) > MAX_BEACON_GAP):
        return "ERROR", "inconclusive radio observation: check channel continuity, drops, and frame quality"
    return "PASS", f"no DUT WPS enrollee probes during the verified {frequency} MHz observation"
