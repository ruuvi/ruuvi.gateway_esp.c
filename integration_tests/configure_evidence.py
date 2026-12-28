"""Allowlisted evidence for the Configure-button check. Never log the input streams."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

HOTSPOT_LED = "RRRRRRRRRRGGGGGGGGGG"
WPS_LED = "RRRRRRRRGRGGGGGGGGGG"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
LOG = re.compile(r"[IWE] \((\d+)\) ([^:]+):\s*(?:\[[^]]+]\s*)?(.*)")
VERSION = re.compile(r"[vV]?\d+\.\d+\.\d+(?:[-+._][a-zA-Z0-9.+=_-]+)?")
INTERFACE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}")
MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
DEVICE_ID = re.compile(r"(?:[0-9a-fA-F]{2}:){7}[0-9a-fA-F]{2}")
BENCH_INSTALL_HINT = (
    "From integration_tests/ run\n"
    "  sudo ./ruuvi-bench-service install\n"
    "If the installer adds you to the ruuvi-bench group, sign out and back in before retrying."
)


class Missing(Exception):
    """Only static, safe diagnostics may be passed to this exception."""


class Mismatch(Exception):
    """An observed contradiction, as distinct from missing or invalid evidence."""


class UnsafeDevice(Mismatch):
    """Identity or boot continuity was lost. Do not issue further writes."""


def require(condition: Any, reason: str) -> None:
    if not condition:
        raise Missing(reason)


def verify(condition: Any, reason: str) -> None:
    if not condition:
        raise Mismatch(reason)


def unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON field")
    return result


def json_object(raw: bytes) -> dict:
    result = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(result, dict), "expected a JSON object")
    return result


def hotspot_auth(raw: bytes) -> dict:
    auth = json_object(raw)
    require("lan" in auth, "missing wizard access context")
    verify(auth["lan"] is False, "wizard did not grant hotspot access")
    return auth


@dataclass(frozen=True, repr=False)
class Config:
    host: str
    mac: str
    device_id: str
    tag: str
    ssid: str
    wifi_password: str | None
    adapter: str
    port: str

    @property
    def hotspot(self) -> str:
        return "Configure Ruuvi Gateway " + self.mac.replace(":", "")[-4:]

    def lab_password(self) -> str:
        password = self.wifi_password
        if (not isinstance(password, str) or not 0 < len(password.encode()) < 64
                or "\0" in password or password == "wifi_password"):
            raise Missing("a valid wifi_password is required to save the lab Wi-Fi profile")
        return password

    @classmethod
    def parse(cls, data: dict) -> Config:
        for key in ("gw_hostname", "gw_mac", "gw_id", "ruuvi_tag", "wifi_ssid"):
            require(isinstance(data.get(key), str) and data[key], f"missing or invalid {key} in secrets.json")
        host, mac, device_id = data["gw_hostname"], data["gw_mac"], data["gw_id"]
        tag, ssid = data["ruuvi_tag"], data["wifi_ssid"]
        password = data.get("wifi_password")
        adapter, port = data.get("wifi_adapter"), data.get("uart_port")
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host), "invalid LAN host")
        require(DEVICE_ID.fullmatch(device_id) and int(device_id.replace(":", ""), 16), "invalid device ID")
        for value in (mac, tag):
            require(MAC.fullmatch(value) and int(value.replace(":", ""), 16), "invalid bench MAC")
        require(mac.upper() != tag.upper(), "ambiguous bench identities")
        require(0 < len(ssid.encode()) < 32 and ssid != "WIFI_SSID" and "\0" not in ssid, "invalid reference SSID")
        if not isinstance(adapter, str) or not INTERFACE.fullmatch(adapter):
            raise Missing(f"missing or invalid top-level wifi_adapter.\n{BENCH_INSTALL_HINT}")
        if port is None:
            port = ""
        require(isinstance(port, str) and (not port or re.fullmatch(r"/dev/ttyUSB\d+", port)),
                "invalid uart_port in secrets.json")
        return cls(host, mac.upper(), device_id.upper(), tag.upper(), ssid,
                   password if isinstance(password, str) else None, adapter, port)


def identity(actual: Any, expected: str) -> None:
    pattern = DEVICE_ID if len(expected) == 23 else MAC
    require(isinstance(actual, str) and pattern.fullmatch(actual), "missing or malformed device identity")
    if actual.upper() != expected:
        raise UnsafeDevice("device identity mismatch")


def version(value: Any) -> str:
    require(isinstance(value, str) and VERSION.fullmatch(value.strip()) and len(value) <= 64,
            "missing or invalid firmware version")
    return "v" + value.strip().lstrip("vV")


def metrics(text: str) -> tuple[dict, int]:
    info = [line for line in text.splitlines() if line.startswith("ruuvigw_info")]
    uptime = [line for line in text.splitlines() if line.startswith("ruuvigw_uptime_us")]
    require(len(info) == len(uptime) == 1, "missing or duplicate metrics samples")
    sample = re.fullmatch(r'ruuvigw_info\{(.*)}\s+1', info[0])
    elapsed = re.fullmatch(r"ruuvigw_uptime_us\s+(\d+)", uptime[0])
    if not sample or not elapsed:
        raise Missing("malformed metrics samples")
    labels = {}
    for pair in sample[1].split(","):
        label = re.fullmatch(r'\s*(\w+)="([^"\\]+)"\s*', pair)
        if not label or label[1] in labels:
            raise Missing("ambiguous metrics labels")
        labels[label[1]] = label[2]
    return labels, int(elapsed[1])


ETH_FIELDS = ("eth_static_ip", "eth_netmask", "eth_gw", "eth_dns1", "eth_dns2")


def ethernet_config(data: dict) -> dict:
    """The hotspot parser initializes Ethernet from defaults before applying these fields."""
    require(type(data.get("eth_dhcp")) is bool and all(isinstance(data.get(k), str) for k in ETH_FIELDS),
            "incomplete Ethernet settings")
    result = {"use_eth": True, "eth_dhcp": data["eth_dhcp"]}
    if data["eth_dhcp"]:
        require(not any(data[k] for k in ETH_FIELDS), "DHCP would discard inactive static Ethernet settings")
    else:
        result.update({k: data[k] for k in ETH_FIELDS})
    return result


def active_uplink(status: dict) -> str:
    require("ssid" in status and isinstance(status.get("ip"), str), "incomplete network status")
    if status["ssid"] is None:
        return "Ethernet"
    ssid = status["ssid"]
    require(isinstance(ssid, str) and 0 < len(ssid.encode()) < 32 and "\0" not in ssid, "invalid active SSID")
    return "Wi-Fi"


def snapshot(data: dict, wifi_ssid: str, uplink: str) -> str:
    # The UI configuration contains settings and storage presence flags, not /status.json.
    for name in ("use_eth", "eth_dhcp", "use_mqtt", "use_http", "ntp_use"):
        require(type(data.get(name)) is bool, "incomplete network or forwarding settings")
    station = data.get("wifi_sta_config")
    if not isinstance(station, dict) or not isinstance(station.get("ssid"), str):
        raise Missing("missing Wi-Fi settings")
    verify(data["use_eth"] is (uplink == "Ethernet"), "configured uplink differs")
    if uplink == "Wi-Fi":
        verify(station["ssid"] == wifi_ssid, "configured Wi-Fi differs")
    stable = {k: v for k, v in data.items() if k not in ("gw_mac", "fw_ver", "nrf52_fw_ver")}
    return json.dumps(stable, sort_keys=True, allow_nan=False, separators=(",", ":"))


def reading(data: dict, cfg: Config) -> tuple[str, int] | None:
    """Return only a volatile sample marker. Require progress within each polling window."""
    body = data.get("data")
    if not isinstance(body, dict) or not isinstance(body.get("tags"), dict):
        raise Missing("malformed history")
    identity(body.get("gw_mac"), cfg.mac)
    matches = [item for key, item in body["tags"].items() if key.upper() == cfg.tag]
    if not matches:
        return None
    require(len(matches) == 1 and isinstance(matches[0], dict), "ambiguous tag reading")
    tag = matches[0]
    key = "timestamp" if "timestamp" in body else "counter"
    marker = tag.get(key)
    require(type(marker) is int and marker >= 0 and isinstance(tag.get("data"), str) and tag["data"],
            "incomplete tag reading")
    if key == "timestamp":
        require(type(body[key]) is int, "invalid history timestamp")
        if not 0 <= body[key] - marker <= 10:
            return None
    return key, marker


class Lines:
    """Bounded stream decoder. A partial final line is never a version or event."""

    def __init__(self):
        self.pending = b""

    def feed(self, chunk: bytes) -> Iterator[str]:
        parts = (self.pending + chunk).split(b"\n")
        self.pending = parts.pop()
        require(len(self.pending) <= 65536, "oversized UART record")
        for line in parts:
            yield ANSI.sub("", line.rstrip(b"\r").decode("utf-8", "replace"))


@dataclass(frozen=True)
class Event:
    name: str
    at: float
    value: int = 0


# Match firmware tags and messages, not strings embedded in configuration or HTTP logs.
MESSAGES = {
    ("reset_task", "The CONFIGURE button has been released"): "released",
    ("reset_task", "CONFIGURE button: Disconnect from Ethernet"): "disconnect Ethernet",
    ("reset_task", "CONFIGURE button: Disconnect from WiFi"): "disconnect Wi-Fi",
    ("ruuvi_gateway", "### Handle event: NETWORK_DISCONNECTED"): "network down",
    ("ruuvi_gateway", "MAIN_TASK_SIG_ACTIVATE_CFG_MODE"): "configuration",
    ("ruuvi_gateway", "MAIN_TASK_SIG_DEACTIVATE_CFG_MODE"): "expiry",
    ("ruuvi_gateway", "DEACTIVATE_CFG_MODE: Resume relaying"): "resume requested",
    ("network", "### callback: on_ap_started"): "AP started",
    ("network", "### callback: on_ap_stopped"): "AP stopped",
    ("network", "callback: cb_on_request_status_json"): "status request",
    ("network", "### Ethernet connected"): "connected Ethernet",
    ("network", "### Wi-Fi connected"): "connected Wi-Fi",
    ("gw_status", "#### SUSPEND RELAYING: cnt_http=0, cnt_mqtt=0"): "suspended",
    ("gw_status", "#### RESUME RELAYING: cnt_http=0 (notify=1), cnt_mqtt=0 (notify=1)"): "resumed",
}


def uart_event(line: str, at: float) -> Event | None:
    # /metrics is echoed over multiple lines. Correlate the exact microsecond sample.
    echo = re.fullmatch(r"ruuvigw_uptime_us (\d+)", line)
    if echo:
        return Event("uptime echo", at, int(echo[1]))
    if line.startswith(("rst:0x", "ets Jul ", "Guru Meditation Error", "Rebooting...")):
        return Event("restart", at)
    match = LOG.fullmatch(line)
    if not match:
        return None
    tick, tag, message = int(match[1]), match[2], match[3]
    if tag in ("boot", "cpu_start") or message.startswith((
        "System restart is activated", "RESET_TASK_SIG_RESTART", "LEDS_TASK_SIG_ON_EV_REBOOT",
        "### Reset reason:", "### Init gw_cfg:", "Reset task started", "Low memory - restart gateway",
    )):
        return Event("restart", at)
    if message.startswith(("Reset button is pressed during boot", "Notify: Cfg erased",
                           "### Set default config", "There is no configuration in flash", "Try to erase NVS")):
        return Event("erase", at)
    if message.startswith(("### callback: on_wps_started", "MESSAGE: ORDER_ENABLE_WPS",
                           "LEDS_TASK_SIG_ON_EV_WPS_ACTIVATED", "WIFI_EVENT_STA_WPS",
                           "### ACTIVATE_CFG_MODE: Disable WPS", "### DEACTIVATE_CFG_MODE: Disable WPS",
                           "### Disable WPS", "Disable WPS")):
        return Event("WPS", at)
    if tag == "LEDS" and message.startswith("LEDS: New blinking mode: "):
        sequence = message.split()[-1]
        mode = {HOTSPOT_LED: "hotspot LED", WPS_LED: "WPS", "R-R-R-R-": "restart",
                "RR--RR--": "erase", "-------R-R": "nRF52 restart"}.get(sequence, "other LED")
        return Event(mode, at)
    if tag == "reset_task" and message.startswith("The CONFIGURE button has been pressed"):
        return Event("pressed", at, tick)
    if tag == "ruuvi_gateway":
        timer = re.fullmatch(r"### Start timer for deactivation of configuration mode after timeout \((\d+) seconds\)",
                             message)
        if timer:
            return Event("timer", at, int(timer[1]))
    name = MESSAGES.get((tag, message))
    return Event(name, at, tick) if name else None


@dataclass(repr=False)
class Startup:
    """Collect one boot. Only the final Init gw_cfg identifies the nRF52."""

    cfg: Config
    esp_mac: str = ""
    revision: str = ""
    at: float = 0
    uart_revision: str = ""
    versions: dict = field(default_factory=dict)
    reset_seen: bool = False
    linked: bool = False
    ready: bool = False

    def probe(self, output: str) -> None:
        # esptool prints the base MAC during identification and again for read_mac.
        chip = re.search(r"(?m)^Chip is ESP32(?:-[A-Za-z0-9-]+)? \(revision v?(\d+(?:\.\d+)?)\)$", output)
        if not chip:
            raise Missing("esptool did not identify an ESP32 and its revision")
        self.revision = chip[1]
        addresses = {value.upper() for value in re.findall(r"(?m)^MAC: (.+)$", output)}
        require(len(addresses) == 1, "missing or conflicting esptool MAC")
        address = addresses.pop()
        require(MAC.fullmatch(address) and not int(address[:2], 16) & 1 and address != "00:00:00:00:00:00",
                "invalid ESP32 base MAC")
        self.esp_mac = address

    def firmware(self, component: str, raw: str) -> None:
        value = version(raw)
        verify(self.versions.setdefault(component, value) == value, "conflicting UART versions for " + component)

    def accept(self, line: str) -> None:
        event = uart_event(line, self.at)
        if event and event.name in ("erase", "WPS", "pressed", "released", "AP started", "hotspot LED"):
            raise UnsafeDevice("unexpected UART indication during startup: " + event.name)
        if line.startswith("rst:0x"):
            verify(not (self.reset_seen or self.uart_revision or self.versions or self.linked), "multiple Gateway boots")
            self.reset_seen = True
        if line.startswith(("Guru Meditation Error", "Rebooting...")):
            raise UnsafeDevice("Gateway restarted during startup")
        match = LOG.fullmatch(line)
        if not match:
            return
        tag, message = match[2].lower(), match[3]
        if self.linked and event and event.name == "restart":
            raise UnsafeDevice("Gateway restarted after initialization")
        if tag in ("boot_comm", "boot") and message.startswith("chip revision:"):
            revision = re.match(r"chip revision: (\d+)\b", message)
            if not revision:
                raise Missing("invalid UART chip revision")
            self.uart_revision = revision[1]
            if self.revision:  # A passively observed boot has no esptool probe.
                verify(self.uart_revision == self.revision.split(".")[0], "ESP32 chip revision differs from esptool")
        elif tag == "cpu_start" and message.startswith("App version:"):
            verify("ESP32" not in self.versions, "multiple Gateway boots")
            self.firmware("ESP32", message.split(":", 1)[1])
        elif tag == "nrf52fw" and message.lstrip("# ").startswith("Firmware on nRF52:"):
            self.firmware("nRF52", message.split(":", 1)[1])
        elif tag == "ruuvi_gateway" and message.startswith("### Init gw_cfg:"):
            fields = re.match(r"### Init gw_cfg: device_id=([^,]+), MAC=([^,]+),", message)
            if not fields:
                raise Missing("invalid Gateway identity on UART")
            # The first record can have a cached MAC, a zero device ID and v255.255.255.
            if fields[1] == "00:00:00:00:00:00:00:00":
                return
            identity(fields[1], self.cfg.device_id)
            identity(fields[2], self.cfg.mac)
            firmware = re.search(r", nRF52_fw_ver=([^,]+)", message)
            if firmware:
                require(firmware[1] != "v255.255.255", "nRF52 firmware identification incomplete")
                self.firmware("nRF52", firmware[1])
            self.linked = True
        elif (event and event.name in ("connected Ethernet", "connected Wi-Fi")) or (
                tag == "ruuvi_gateway" and message == "### Handle event: NETWORK_CONNECTED"):
            require(self.linked, "missing final Gateway identity on UART")
            self.ready = True
