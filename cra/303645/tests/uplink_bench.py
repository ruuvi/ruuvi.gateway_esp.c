"""Shared physical Ethernet / Wi-Fi fixture for initialized LAN assessments.

The caller owns the authenticated preflight, LAN checks and verdict. This fixture owns
the configuration hotspot, station selection and verified return to wired operation.
"""

from __future__ import annotations

import ipaddress
import json
import sys
import tempfile
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

import requests

from lib.bench_service import SETUP_IP, SETUP_NETWORK, AdapterChanged
from lib.config import default_config_values
from lib.errors import GatewayConnectionError, InvalidSetup
from lib.evidence import EvidenceLog, utc_now
from lib.gateway import EncryptedJsonEnvelope, GatewayApi, GatewayCfgDesc, GatewayClient, InteractiveChallengeRequest
from lib.http_api import HttpHeader, HttpMethod, HttpStatus
from lib.models import DutConfig, ProgressReporter
from uplink_radio import SETTINGS, HotspotClosed, HotspotUnavailable, IdentityMismatch, ServiceStation, Station, mac

STATIC_ETH_FIELDS: tuple[str, ...] = ("eth_static_ip", "eth_netmask", "eth_gw", "eth_dns1", "eth_dns2")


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


class UnsafeBaseline(InvalidSetup):
    """Operator-safe explanation of a configuration that prevents setup or recovery."""


class RecoveryEvidence(EvidenceLog):
    """Abort ordinary acquisition on reporting errors and let recovery continue."""

    def __init__(self, log: EvidenceLog) -> None:
        self.log: EvidenceLog = log
        super().__init__(log.path, log._stream, log.started_at)
        self.recovering: bool = False
        self.failure: Exception | None = None

    @property
    def failed(self) -> bool:
        return self.failure is not None

    def attempt(self, operation: Callable[[], None]) -> None:
        try:
            operation()
        except Exception as error:  # Reporting failures are re-raised until recovery begins.
            error: Exception
            if self.failure is None:
                self.failure = error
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
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local or ip in SETUP_NETWORK:
        return None
    return str(ip)


def verify_transport(
    gateway: GatewayClient, session: requests.Session | None, baseline: dict[str, Any] | None,
    expected: dict[str, Any] | None, transport: str | None, address: str, log: EvidenceLog,
) -> None:
    """Require the authenticated configuration and live status to agree with the selected uplink."""
    if session is None or baseline is None or transport not in ("Ethernet", "Wi-Fi"):
        raise InvalidSetup("Missing authenticated configuration")
    if expected is not None and not same_public_value(baseline, expected):
        raise InvalidSetup(f"{transport} configuration differs from the verified configuration")
    response: requests.Response = gateway.request(session, HttpMethod.GET, GatewayApi.STATUS)
    if response.status_code != HttpStatus.C_200_OK:
        raise InvalidSetup(f"Authenticated GET /status.json returned {response.status_code}")
    status: dict[str, Any] = gateway.response_json(response, GatewayApi.STATUS, dict)
    ethernet: bool = transport == "Ethernet"
    ssid: str | None = None if ethernet else gateway.config.wifi_ssid
    if (baseline.get(GatewayCfgDesc.USE_ETH) is not ethernet
            or connected_ip(status, ssid) != address):
        raise InvalidSetup(f"Expected active {transport} at {address}. Check /status.json in the log.")
    log.write("VERIFIED TRANSPORT", {"interface": transport, "ip": address})


class UplinkBench(ABC):
    def __init__(self, config: DutConfig, log: RecoveryEvidence, progress: ProgressReporter,
                 report: Callable[[str], None], session_factory: Callable[[], requests.Session],
                 *, prefix: str, settings: Path = SETTINGS) -> None:
        self.config: DutConfig = config
        self.log: RecoveryEvidence = log
        self.progress: ProgressReporter = progress
        self.report: Callable[[str], None] = report
        self.directory: Path = Path(tempfile.mkdtemp(prefix=prefix, dir=log.path.parent)).resolve()
        self.radio: ServiceStation = ServiceStation(config, self.directory, log, report, settings=settings)
        self.baseline: dict[str, Any] = {}
        self._wifi_requested: bool = False
        self.ethernet_address: str = ""
        self.station: str | None = None
        self.recovery: str | None = None
        self.results: dict[str, str] = {"Ethernet recovery": "NOT RUN", "Host radio restoration": "NOT RUN"}

        def setup_session() -> requests.Session:
            session: requests.Session = session_factory()
            try:
                self.radio.bind(session)
            except (Exception, KeyboardInterrupt):
                session.close()
                raise
            return session

        self.hotspot: GatewayClient = GatewayClient(
            replace(config, gw_hostname=SETUP_IP), log, session_factory=setup_session, timeout=(4, 10),
        )

    def save(self, name: str, payload: dict[str, Any]) -> None:
        def write() -> None:
            (self.directory / name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        self.log.attempt(write)

    @abstractmethod
    def ethernet(self, address: str, expected: dict[str, Any] | None = None) -> dict[str, Any]:
        """Authenticate Ethernet, check the active transport and return the full configuration."""

    @abstractmethod
    def scan(self, transport: str, address: str, expected: dict[str, Any]) -> bool:
        """Run the unit's LAN assessment and return whether the workflow can proceed."""

    def check_setup_baseline(self) -> None:
        # The remote configuration timer leaves too little time for two full scans.
        if self.baseline.get(GatewayCfgDesc.REMOTE_CFG_USE) is not False:
            raise UnsafeBaseline("Automatic hotspot closure requires remote_cfg_use to be false")
        gateway_mac: str = self.config.gw_mac.upper()
        # Setup saves reapply MQTT defaults. Restoring DHCP also resets the
        # Ethernet profile and the firmware ignores any supplied static values.
        fields: tuple[str, ...] = (GatewayCfgDesc.MQTT_DATA_FORMAT,)
        if self.baseline["eth_dhcp"]:
            fields += STATIC_ETH_FIELDS
        defaults: dict[str, Any] = default_config_values(fields)
        defaults.update({
            GatewayCfgDesc.MQTT_PREFIX: f"ruuvi/{gateway_mac}/",
            GatewayCfgDesc.MQTT_CLIENT_ID: gateway_mac,
        })
        field: str
        value: Any
        for field, value in defaults.items():
            if not same_public_value(self.baseline.get(field), value):
                if field in STATIC_ETH_FIELDS:
                    raise UnsafeBaseline(f"Missing or non-default {field}. Restoring DHCP would reset Ethernet settings")
                raise UnsafeBaseline(f"Missing or non-default {field}. Closing setup could reset MQTT settings")

    def discover(self, address: str, local_ip: Callable[[str], str], validate: Callable[[], None]) -> None:
        if not self.config.wifi_ssid or not sys.stdin.isatty():
            raise InvalidSetup("Set wifi_ssid and use an interactive terminal for the CONFIGURE prompts")
        self.radio.check_tools()
        stations: list[Station] = self.radio.check_host_network(address)
        self.radio.lan_source = local_ip(address)
        if self.radio.target is None or self.radio.target.route.source != self.radio.lan_source:
            raise InvalidSetup("LAN source differs from the verified Ethernet route")
        self.ethernet_address = address
        self.baseline = self.ethernet(address)
        sta: Any = self.baseline.get(GatewayCfgDesc.WIFI_STA_CONFIG)
        if not isinstance(sta, dict) or sta.get(GatewayCfgDesc.SSID) not in ("", self.config.wifi_ssid):
            raise InvalidSetup("Use a dedicated Ethernet gateway with an empty or matching lab Wi-Fi SSID.")
        if not sta[GatewayCfgDesc.SSID] and not self.config.wifi_password:
            raise InvalidSetup("Set wifi_password to provision a new lab profile")
        if (self.baseline.get(GatewayCfgDesc.USE_ETH) is not True
                or not isinstance(self.baseline.get("fw_ver"), str) or not self.baseline["fw_ver"]
                or type(self.baseline.get("eth_dhcp")) is not bool):
            raise InvalidSetup("Missing firmware version or Ethernet configuration")
        self.check_setup_baseline()
        validate()
        self.save("baseline.json", self.baseline)
        self.report(f"Radio evidence directory: {self.directory}")
        if not sta[GatewayCfgDesc.SSID]:
            self.report("First Wi-Fi connection will save the lab credentials on this gateway. "
                        "They remain saved after Ethernet is restored. Use a dedicated DUT only.")
        self.progress.step("Discovering the dedicated adapter and the lab router")
        self.radio.discover(stations)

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

    def verify_identity(self) -> dict[str, Any]:
        info: dict[str, Any] = self.request(HttpMethod.GET, GatewayApi.INFO)
        if (str(info.get("DEVICE_ID")).lower() != self.config.gw_id.lower()
                or str(info.get("DEVICE_ADDR")).lower() != self.config.gw_mac.lower()
                or info.get("ESP_FW") != self.baseline["fw_ver"]):
            raise IdentityMismatch("Hotspot identity or firmware differs from the authenticated Ethernet DUT")
        station: str = mac(info.get("WIFI_MAC"))
        ethernet: str = mac(info.get("ETHERNET_MAC"))
        if (station in (self.radio.router.bssid, ethernet, self.config.gw_mac.lower())
                or self.station not in (None, station)):
            raise IdentityMismatch("Ambiguous or changed Wi-Fi station identity")
        if self.radio.ethernet not in (None, ethernet):
            raise IdentityMismatch("Gateway Ethernet MAC changed between visits")
        self.station = station
        self.radio.station = station
        self.radio.ethernet = ethernet
        return info

    def configure(self, reason: str, *, uncertain: bool = False) -> None:
        self.radio.release()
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
                self.save(identity_file, self.verify_identity())
            except GatewayConnectionError:
                if not recovering:
                    raise
                # The 60-second setup timer can expire between DHCP and GET /info.json.
                # Drop the stale lease and check all channels before asking for CONFIGURE.
                self.report("The gateway stopped responding after DHCP. Searching again for the setup hotspot.")
                self.radio.join(stop_if_closed=True)
                self.save(identity_file, self.verify_identity())
        except (HotspotUnavailable, GatewayConnectionError) as error:
            error: HotspotUnavailable | GatewayConnectionError
            if not recovering:
                raise
            if self.radio.lease:
                self.radio.leave()
            closed: bool = isinstance(error, HotspotClosed)
            if isinstance(error, GatewayConnectionError):
                self.report("The gateway identity check is still unreachable after reconnecting.")
            else:
                self.report(f"Could not rejoin the setup hotspot for Ethernet recovery. {error}")
            self.configure("reopen setup for Ethernet recovery", uncertain=not closed)
            self.radio.join()
            self.save(identity_file, self.verify_identity())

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
            self._wifi_requested = True
            self.request(HttpMethod.POST, GatewayApi.CONNECT, {"ssid": self.config.wifi_ssid, "password": None})
            return
        if not self.config.wifi_ssid or not self.config.wifi_password:
            raise InvalidSetup("Missing lab Wi-Fi configuration")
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
            self._wifi_requested = True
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

    def _recovery_config(self, *, allow_wifi: bool) -> dict[str, Any]:
        try:
            current: dict[str, Any] = self.request(HttpMethod.GET, GatewayApi.CONFIG)
        except GatewayConnectionError:
            self.reconnect(recovering=True)
            current = self.request(HttpMethod.GET, GatewayApi.CONFIG)
        # A lost reply leaves two possible outcomes. The switch may have applied
        # even though the caller never received confirmation.
        if same_public_value(current, self.baseline):
            return current
        if allow_wifi and same_public_value(current, self.wifi_config(ethernet=False)):
            return current
        raise UnsafeBaseline("Unexpected Gateway configuration during Ethernet recovery")

    def restore(self, *, wifi: bool) -> str:
        if self.radio.cleanup_failed:
            raise InvalidSetup("Host radio restoration is unverified")
        self.radio.prepare_recovery()
        if not self.radio.lease:
            if wifi:
                self.configure("return the gateway to Ethernet")
            self.reconnect(recovering=True)
        else:
            try:
                self.save("recovery-info.json", self.verify_identity())
            except GatewayConnectionError:
                self.reconnect(recovering=True)
        # Disconnect affects the current uplink. Check again afterwards because
        # restoring DHCP can erase changes that the final comparison would miss.
        allow_wifi: bool = wifi and self._wifi_requested
        self._recovery_config(allow_wifi=allow_wifi)
        self.request(HttpMethod.DELETE, GatewayApi.CONNECT)
        current: dict[str, Any] = self._recovery_config(allow_wifi=allow_wifi)
        if current[GatewayCfgDesc.USE_ETH] is False:
            fields: tuple[str, ...] = ("use_eth", "eth_dhcp")
            if not self.baseline["eth_dhcp"]:
                fields += STATIC_ETH_FIELDS
            self.request(HttpMethod.POST, GatewayApi.CONFIG, {k: self.baseline[k] for k in fields})
        self.request(HttpMethod.POST, GatewayApi.CONNECT, {"ssid": None, "password": None})
        address: str = self.wait_connected(None)
        restored: dict[str, Any] = self.request(HttpMethod.GET, GatewayApi.CONFIG)
        self.save("restored.json" if wifi else "after-setup.json", restored)
        if not same_public_value(restored, self.baseline):
            if not allow_wifi or not same_public_value(restored, self.wifi_config(ethernet=True)):
                raise InvalidSetup("Unexpected public configuration change after Ethernet restoration")
            self.report("The lab station profile remains saved. All other public fields match the Ethernet baseline.")
        self.close_hotspot()
        self.ethernet(address, restored)
        self.report(f"Verified authenticated Ethernet recovery at {address}.")
        return address

    def _verify_setup(self, snapshot: str | None) -> None:
        info: dict[str, Any] = self.verify_identity()
        if snapshot is not None:
            self.save(snapshot, info)
        if not same_public_value(self.request(HttpMethod.GET, GatewayApi.CONFIG), self.baseline):
            raise InvalidSetup("Hotspot configuration differs from the authenticated baseline")

    def _enter_setup(self, snapshot: str) -> Exception | None:
        """Return a reporting failure only after proving it is safe to restore Ethernet."""
        try:
            self.radio.join()
            self._verify_setup(snapshot)
        except Exception as error:
            error: Exception
            if not self.radio.lease or self.log.failure is not error:
                raise
            # Association alone can suspend Ethernet. Repeat only the read-only
            # checks with best-effort logging. A mismatch must still block all writes.
            self.log.recovering = True
            try:
                self.log.exception(error)  # noqa: TRY401 - EvidenceLog needs the original exception.
                self._verify_setup(None)
            finally:
                self.log.recovering = False
            return error
        return None

    @contextmanager
    def setup(self, *, wifi: bool) -> Iterator[None]:
        self._wifi_requested = False
        if wifi and not self.baseline[GatewayCfgDesc.WIFI_STA_CONFIG][GatewayCfgDesc.SSID]:
            self.report("This step saves the lab Wi-Fi credentials on the gateway. "
                        "Cancel before pressing CONFIGURE if the profile must remain empty.")
        self.configure("connect to lab Wi-Fi" if wifi else "open the setup hotspot")
        self.results["Ethernet recovery"] = "ERROR"
        try:
            failure: Exception | None = self._enter_setup("wifi-info.json" if wifi else "dut-info.json")
        except (Exception, KeyboardInterrupt):
            if not self.radio.association_attempted:
                self.results["Ethernet recovery"] = "NOT RUN"
                self.recovery = ("USER ACTION REQUIRED: No hotspot connection was attempted. "
                                 "Check Ethernet and wait for the gateway setup hotspot to close before retrying.")
                raise
            # Associating alone can suspend Ethernet. Never write to an unidentified hotspot.
            self.recovery = ("USER ACTION REQUIRED: Setup identity or configuration unverified. Check Ethernet "
                             "on the intended gateway and close its configuration hotspot before retrying.")
            raise
        safe_to_restore: bool = True
        try:
            if failure is not None:
                raise failure
            yield
        except (IdentityMismatch, AdapterChanged):
            safe_to_restore = False
            self.recovery = "Setup identity changed. Check the intended Gateway and restore Ethernet manually."
            raise
        except (Exception, KeyboardInterrupt) as original:
            original: BaseException
            # Recovery may raise its own exception. Save the initiating failure first.
            self.log.recovering = True
            self.log.exception(original)  # noqa: TRY401 - EvidenceLog requires the exception for the traceback.
            raise
        finally:
            if safe_to_restore:
                self._recover(wifi)
        if self.log.failed:
            raise InvalidSetup("Evidence recording failed during recovery")

    def _recover(self, wifi: bool) -> None:
        self.log.recovering = True
        try:
            if wifi:
                self.log.attempt(lambda: self.progress.step("Restoring and verifying Ethernet"))
            self.ethernet_address = self.restore(wifi=wifi)
            self.results["Ethernet recovery"] = "PASS"
        except (Exception, KeyboardInterrupt):
            self.recovery = (self.recovery or "") + (
                " USER ACTION REQUIRED: Ethernet recovery unverified. Compare the intended Gateway's settings "
                "with baseline.json and preserve unexpected changes before restoring Ethernet manually."
            )
            raise
        finally:
            self.log.recovering = False

    def measure_uplinks(self, before_ethernet: Callable[[], None] | None = None) -> bool:
        """Record acquisition errors before unwinding the independent host reservation."""
        completed: bool = False
        self.results["Host radio restoration"] = "ERROR"
        try:
            self.radio.verify_closed()
            if before_ethernet is not None:
                before_ethernet()
            if self.scan("Ethernet", self.ethernet_address, self.baseline):
                completed = self.run_wifi()
        except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 - Log runner failures before cleanup.
            error: Exception | KeyboardInterrupt
            if isinstance(error, AdapterChanged):
                self.radio.cleanup_failed = True
            self._report_failure(error)
        finally:
            try:
                self.radio.release()
            except (Exception, KeyboardInterrupt) as cleanup:  # noqa: BLE001 - Record independent cleanup failure.
                cleanup: Exception | KeyboardInterrupt
                self._report_failure(cleanup)
                completed = False
            else:
                if not self.radio.cleanup_failed:
                    self.results["Host radio restoration"] = "PASS"
        return completed and not self.log.failed and not self.radio.cleanup_failed

    @staticmethod
    def describe_error(error: BaseException) -> str:
        return f"{type(error).__name__}: {error}"

    def _report_failure(self, error: BaseException) -> None:
        self.log.recovering = True
        try:
            self.log.exception(error)
            self.report(f"Bench ERROR: {self.describe_error(error)}")
        finally:
            self.log.recovering = False

    def report_recovery(self) -> None:
        self.report(f"Ethernet recovery: {self.results['Ethernet recovery']}")
        self.report(f"Host radio restoration: {self.results['Host radio restoration']}")
        if self.results["Host radio restoration"] == "ERROR":
            self.recovery = ((self.recovery or "") + " Check the host adapter, NetworkManager and LAN routes.").strip()

    def run_wifi(self) -> bool:
        self.progress.step("Switching the verified gateway to the lab Wi-Fi network")
        completed: bool = False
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
            completed = self.scan("Wi-Fi", address, expected)
        return completed
