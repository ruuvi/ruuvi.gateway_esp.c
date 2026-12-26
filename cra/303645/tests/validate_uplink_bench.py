"""Validate the shared CRA uplink bench on a dedicated Gateway. Both modes use real hardware."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import requests

from lib.bench_service import AdapterChanged, BenchClient, BenchLan, RadioTarget, bench_connection, radio_target
from lib.config import AUTHENTICATION_DEFAULT_FIELDS, InvalidConfig, default_config_values, load_dut_config
from lib.evidence import EvidenceLog
from lib.gateway import GatewayCfgDesc, GatewayCfgLanAuthType, GatewayClient, InteractiveAuthResult
from lib.http_api import GatewayApi, HttpMethod, HttpStatus
from lib.models import DutConfig, ProgressReporter
from uplink_bench import RecoveryEvidence, UnsafeBaseline, UplinkBench, same_public_value, verify_transport
from validate_bench_service_client import ValidationError, check_connection, station_verifier

HERE: Path = Path(__file__).resolve().parent
# UplinkBench checks the shared MQTT and remote configuration requirements.
DEFAULTS: tuple[str, ...] = AUTHENTICATION_DEFAULT_FIELDS + (
    "scan_default", "scan_coded_phy", "scan_1mbit_phy", "scan_2mbit_phy",
    "scan_channel_37", "scan_channel_38", "scan_channel_39",
)


class SummaryLog(EvidenceLog):
    """Record milestones and HTTP metadata. The fixture keeps its own private JSON snapshots."""

    def write(self, label: str, value: Any = "") -> None:
        if label == "VERIFIED TRANSPORT":
            super().write(label, value)

    def write_http_request(self, request: requests.PreparedRequest) -> None:
        self.write_line(f"HTTP {request.method}")

    def write_http_response(self, response: requests.Response) -> None:
        self.write_line(f"HTTP response {response.status_code}")

    def exception(self, error: BaseException) -> None:
        self.write_line(f"Error type {type(error).__name__}")


def load_settings(root: Path) -> tuple[DutConfig, Path]:
    env: Path = root / "cra/303645/tests/.env"
    settings: Path = root / "integration_tests/.test_results/secrets.json"
    if not env.is_file() or not settings.is_file():
        raise ValidationError("Missing cra/303645/tests/.env or integration_tests/.test_results/secrets.json. "
                              "Use --settings-from with the configured checkout root")
    try:
        config: DutConfig = load_dut_config(env)
    except (InvalidConfig, UnicodeError) as error:
        error: InvalidConfig | UnicodeError
        raise ValidationError("Check the Gateway and Wi-Fi fields in .env") from error
    if not int(config.gw_id.replace(":", ""), 16) or not int(config.gw_mac.replace(":", ""), 16):
        raise ValidationError("Set nonzero Gateway identities in .env")
    if not config.wifi_ssid or len(config.wifi_ssid.encode()) > 31 or not config.wifi_ssid.isprintable():
        raise ValidationError("Set a printable 1-31 byte wifi_ssid and matching wifi_password in .env")
    return config, settings


class UplinkValidator(UplinkBench):
    """Exercise the fixture using only the configured Gateway's authenticated LAN API."""

    def __init__(self, config: DutConfig, settings: Path, log: RecoveryEvidence, *, live: bool,
                 output: Callable[[str], None], session_factory: Callable[[], requests.Session]) -> None:
        self.live: bool = live
        self.session_factory: Callable[[], requests.Session] = session_factory

        def report(message: str) -> None:
            log.attempt(lambda: output(message))
            log.write_line(message)

        super().__init__(config, log, ProgressReporter(report, 3 if live else 1), report, session_factory,
                         prefix="radio-", settings=settings)

    @staticmethod
    def describe_error(error: BaseException) -> str:
        # Network and configuration exceptions can contain settings or response data.
        if isinstance(error, (KeyboardInterrupt, EOFError)):
            return "Operator cancelled or input closed"
        return str(error) if isinstance(error, (AdapterChanged, ValidationError, UnsafeBaseline)) else type(error).__name__

    def safe_defaults(self) -> None:
        defaults: dict[str, Any] = default_config_values(DEFAULTS)
        field: str
        value: Any
        for field, value in defaults.items():
            if field not in self.baseline or not same_public_value(self.baseline[field], value):
                raise ValidationError(f"Non-default or missing {field}. Review the dedicated bench settings")
        if self.baseline.get("eth_dhcp") is not True:
            raise ValidationError("Use DHCP on Ethernet with a stable lease")

    def check_neighbor(self, transport: str, address: str, target: RadioTarget) -> None:
        if transport == "Ethernet":
            ethernet: str = BenchLan(self.config.gw_mac, lan_only=True).target(address)
            if self.radio.ethernet not in (None, ethernet):
                raise ValidationError("Gateway Ethernet identity changed")
            self.radio.ethernet = ethernet
            return

        # The Wi-Fi MAC comes from the verified setup session, independently of the nRF52 MAC.
        interface: str = target.route.interface
        rows: Any = json.loads(self.radio.command("ip", "-j", "-4", "neigh", "show", "to", address,
                                                  "dev", interface, timeout=5))
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ValidationError("Missing or ambiguous Gateway Wi-Fi neighbor")
        row: dict[str, Any] = rows[0]
        if (row.get("dst") != address or row.get("dev", interface) != interface
                or str(row.get("lladdr", "")).lower() != self.station
                or any(state in row.get("state", []) for state in ("FAILED", "INCOMPLETE"))):
            raise ValidationError("Unexpected Gateway Wi-Fi identity")

    def read_lan(self, transport: str, address: str, expected: dict[str, Any] | None) -> dict[str, Any]:
        target: RadioTarget | None = self.radio.target
        if self.radio.active is not None or target is None or target.route.gateway is not None:
            raise ValidationError("Release the radio and use an independent on-link LAN")
        if transport == "Ethernet" and address != target.address:
            raise ValidationError("Ethernet address changed during validation")
        radio_target(self.radio.settings, self.config, previous=replace(target, address=address))
        client: GatewayClient = GatewayClient(replace(self.config, gw_hostname=address), self.log,
                                              session_factory=self.session_factory, timeout=(4, 10))
        session: requests.Session
        with client.new_session() as session:
            probe: requests.Response = client.request(session, HttpMethod.GET, GatewayApi.AUTH)
            if probe.status_code != HttpStatus.C_401_UNAUTHORIZED:
                raise ValidationError("Expected the initialized Gateway's default LAN login")
        self.check_neighbor(transport, address, target)
        login: InteractiveAuthResult = client.authenticate_interactive("Admin", self.config.gw_id)
        with login.session:
            if (login.login_response.status_code != HttpStatus.C_200_OK
                    or login.auth_payload.get(GatewayCfgDesc.LAN_AUTH_TYPE) != GatewayCfgLanAuthType.DEFAULT):
                raise ValidationError("Expected default LAN authentication on the dedicated Gateway")
            snapshot: dict[str, Any] = {}
            index: int
            for index in range(2):
                response: requests.Response = client.request(login.session, HttpMethod.GET, GatewayApi.CONFIG)
                if response.status_code != HttpStatus.C_200_OK:
                    raise ValidationError("Cannot read Gateway configuration")
                current: dict[str, Any] = client.response_json(response, GatewayApi.CONFIG, dict)
                if str(current.get(GatewayCfgDesc.GW_MAC, "")).lower() != self.config.gw_mac.lower():
                    raise ValidationError("Gateway nRF52 MAC differs from .env")
                if index and not same_public_value(current, snapshot):
                    raise ValidationError("Configuration changed during verification")
                snapshot = current
            verify_transport(client, login.session, snapshot, expected, transport, address, self.log)
        self.report(f"PASS  Verified {transport} identity, configuration and status")
        return snapshot

    def ethernet(self, address: str, expected: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.read_lan("Ethernet", address, expected)

    def scan(self, transport: str, address: str, expected: dict[str, Any]) -> bool:
        self.read_lan(transport, address, expected)
        return True

    def cycle(self, prompt: Callable[[str], str]) -> None:
        self.report("Keep Ethernet connected. This will interrupt service and change the Gateway uplink.")
        if prompt("Type SWITCH to authorize the cycle on this dedicated Gateway: ") != "SWITCH":
            raise ValidationError("Cancelled before switching")
        try:
            completed: bool = self.measure_uplinks()
        finally:
            self.report_recovery()
            if self.recovery:
                self.report(self.recovery)
        if not completed or any(result != "PASS" for result in self.results.values()):
            raise ValidationError("Uplink validation incomplete")

    def final_check(self, label: str, operation: Callable[[], None]) -> None:
        try:
            operation()
        except (Exception, KeyboardInterrupt) as error:
            error: BaseException
            message: str = f"{label} unverified ({self.describe_error(error)})"
            self.report(f"ERROR {message}")
            raise ValidationError(message) from error

    def validate(self, prompt: Callable[[str], str]) -> None:
        self.report("RUN   Service and independent wired LAN preflight")
        check_connection()
        service: BenchClient
        with bench_connection(assessment=self.config.gw_mac) as service:
            service.confirm("close")
        target: RadioTarget = radio_target(self.radio.settings, self.config)
        if target.route.gateway is not None:
            raise ValidationError("The Gateway must be on the directly connected lab LAN")
        verify_host: Callable[[], None] = station_verifier(self.config, target)

        def source(address: str) -> str:
            if address != target.address or self.radio.target != target:
                raise ValidationError("Initial radio target changed")
            return target.route.source

        def verify_route() -> None:
            radio_target(self.radio.settings, self.config, previous=target)

        # Each check still runs if an earlier cleanup fails or the operator cancels.
        cleanup: ExitStack
        with ExitStack() as cleanup:
            cleanup.callback(self.final_check, "Fresh service connection", check_connection)
            cleanup.callback(self.final_check, "Original LAN route", verify_route)
            cleanup.callback(self.final_check, "Host station restoration", verify_host)
            cleanup.callback(self.final_check, "Radio release", self.radio.release)
            try:
                self.discover(target.address, source, self.safe_defaults)
                if self.live:
                    self.cycle(prompt)
                else:
                    self.radio.verify_closed()
                    self.ethernet(target.address, self.baseline)
                    self.report("PASS  Reference AP, closed setup hotspot, released radio and unchanged Ethernet")
            except (Exception, KeyboardInterrupt) as error:
                error: BaseException
                # A failing ExitStack callback can replace the initiating exception.
                self._report_failure(error)
                raise
        self.report("PASS  Host station, routes and fresh service connection")


def main(
    argv: list[str] | None = None, *, directory: Path = HERE,
    output: Callable[[str], None] = print, prompt: Callable[[str], str] = input,
    session_factory: Callable[[], requests.Session] = requests.Session,
) -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode: argparse._MutuallyExclusiveGroup = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="verify Ethernet and the radio without changing the Gateway")
    mode.add_argument("--live", action="store_true", help="confirm an Ethernet to Wi-Fi to Ethernet cycle")
    parser.add_argument("--settings-from", type=Path, default=directory.parents[2], metavar="ROOT",
                        help="repository root containing .env and the saved adapter (default this checkout)")
    args: argparse.Namespace = parser.parse_args(argv)
    if not sys.platform.startswith("linux") or os.geteuid() == 0 or not sys.stdin.isatty():
        output("ERROR Run as the ordinary Linux bench operator from an interactive terminal")
        return 2

    mask: int = os.umask(0o077)
    try:
        logs: Path = directory / "logs"
        logs.mkdir(exist_ok=True)
        folder: Path = Path(tempfile.mkdtemp(prefix="uplink-", dir=logs))
        log: RecoveryEvidence = RecoveryEvidence(SummaryLog.create(folder, "summary"))
        verdict: str = "ERROR"
        try:
            output(f"Private results in {folder}")
            config: DutConfig
            settings: Path
            config, settings = load_settings(args.settings_from.expanduser().resolve())
            validator: UplinkValidator = UplinkValidator(config, settings, log, live=args.live, output=output,
                                                        session_factory=session_factory)
            validator.validate(prompt)
            verdict = "PASS"
        except (Exception, KeyboardInterrupt) as error:
            error: BaseException
            reason: str = UplinkValidator.describe_error(error)
            log.exception(error)  # noqa: TRY401 - The summary records only the exception type.
            output(f"ERROR {reason}. Check the Gateway, host network and adapter before retrying.")
            log.write_line(f"ERROR {reason}")
            return 2
        finally:
            log.finish(verdict)
    except OSError as io_error:
        io_error: OSError
        output(f"ERROR Cannot record validation evidence ({type(io_error).__name__})")
        return 2
    finally:
        os.umask(mask)
    output("PASS  Uplink validation complete" if args.live else "PASS  Uplink preflight complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
