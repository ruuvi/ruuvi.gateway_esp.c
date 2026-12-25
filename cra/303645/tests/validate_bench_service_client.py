"""Operator checks for the CRA client. Only explicit --live may use the dedicated station."""

from __future__ import annotations

import argparse
import os
import sys
import time
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, NoReturn
from unittest.mock import patch

import requests
from urllib3.exceptions import HTTPError

from lib import bench_service
from lib.bench_service import (
    SETUP_IP,
    BenchClient,
    BenchLan,
    BenchRadio,
    RadioCleanupError,
    RadioTarget,
    ScanInterrupted,
    bench_connection,
    open_radio,
    radio_target,
)
from lib.config import InvalidConfig, load_dut_config
from lib.errors import GatewayConnectionError, InvalidSetup
from lib.evidence import EvidenceLog
from lib.gateway import GatewayClient
from lib.http_api import GatewayApi, HttpMethod, HttpStatus
from lib.models import DutConfig

HERE: Path = Path(__file__).resolve().parent
MAX_BODY: int = 1024 * 1024
SCAN_SECONDS: int = 55
EXPIRY_SECONDS: int = 65
LAN_RECOVERY_SECONDS: int = 55


class CheckFailed(Exception):
    """The bench ran a check and the observed result was wrong."""


class ValidationError(InvalidSetup):
    """An operator-facing diagnostic with no private settings or HTTP contents."""


class ValidationLog(EvidenceLog):
    """Keep the validator's HTTP evidence small, even for a large setup wizard."""

    def write_http_response(self, response: requests.Response) -> None:
        self.write("HTTP RESPONSE", {
            "status": response.status_code,
            "encoding": response.headers.get("Content-Encoding", "identity").strip().lower(),
            "wire_bytes": response.raw.tell(),
            "decoded_bytes": len(response.content),
        })


def decode_gzip(wire: bytearray) -> bytes:
    decoder: zlib._Decompress = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        body: bytes = decoder.decompress(wire, MAX_BODY + 1)
    except zlib.error as error:
        error: zlib.error
        raise ValidationError("Invalid gzip response") from error
    if len(body) > MAX_BODY:
        raise ValidationError("The decoded HTTP response exceeds 1 MiB")
    if not decoder.eof or decoder.unused_data:
        raise ValidationError("Truncated gzip response or unexpected trailing data")
    return body


def bound_response(response: requests.Response, **_kwargs: Any) -> None:
    """Run before Requests can buffer a body, even while preparing a disabled redirect."""
    with response:
        encoding: str = response.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding not in ("identity", "gzip"):
            raise ValidationError("Unsupported HTTP content encoding")
        length: str | None = response.headers.get("Content-Length")
        if length is not None:
            if not length.isascii() or not length.isdecimal():
                raise ValidationError("Invalid HTTP Content-Length")
            length = length.lstrip("0") or "0"
            if len(length) > len(str(MAX_BODY)) or int(length) > MAX_BODY:
                raise ValidationError("HTTP response exceeds 1 MiB on the wire")

        wire: bytearray = bytearray()
        try:
            while len(wire) <= MAX_BODY:
                count: int = min(64 * 1024, MAX_BODY + 1 - len(wire))
                block: bytes = response.raw.read(count, decode_content=False)
                if not block:
                    break
                wire.extend(block)
        except (OSError, HTTPError) as error:
            error: OSError | HTTPError
            raise GatewayConnectionError("Incomplete HTTP response") from error
        if len(wire) > MAX_BODY:
            raise ValidationError("HTTP response exceeds 1 MiB on the wire")
        if length is not None and len(wire) != int(length):
            raise ValidationError("HTTP response length differs from Content-Length")
        # Keep Requests' JSON and content APIs on the validated bytes after the stream closes.
        response._content = decode_gzip(wire) if encoding == "gzip" else bytes(wire)


def validation_session(client: GatewayClient) -> requests.Session:
    session: requests.Session = client.new_session()
    session.stream = True
    session.headers["Accept-Encoding"] = "gzip, identity"
    session.hooks["response"].append(bound_response)
    return session


def check_connection() -> None:
    """Use separate connections because the synthetic DHCP check ends its session."""
    client: BenchClient
    with bench_connection() as client:
        client.confirm("close")
    with bench_connection(dhcp=True) as client:
        client.confirm("dhcp_check")


def station_verifier(config: DutConfig, target: RadioTarget) -> Callable[[], None]:
    """Reuse the service validator's read-only host checks only for live pre-take visits."""
    # The integration scripts are siblings with local imports. Never import from a settings directory.
    sys.path.insert(0, str(HERE.parents[2] / "integration_tests"))
    try:
        from configure_radio import RadioConfig
        from validate_bench_service import Baseline, check_restoration, snapshot
    finally:
        sys.path.pop(0)

    suffix: str = config.gw_mac.replace(":", "")[-4:].upper()
    station: RadioConfig = RadioConfig(target.adapter, "Configure Ruuvi Gateway " + suffix, config.wifi_ssid or "")
    baseline: Baseline = snapshot(station)

    def verify() -> None:
        check_restoration(station, baseline)

    return verify


def pre_take_visit(settings: Path, config: DutConfig, target: RadioTarget, *, drop: bool) -> None:
    """Exercise open_radio on a fresh connection, stopping before any takeover request."""
    unavailable: InvalidSetup = InvalidSetup("Simulated host bind failure")
    timeout: TimeoutError = TimeoutError("Simulated lost reservation reply")
    sent: list[str] = []
    request: Callable[..., Any] = BenchClient.request
    decode: Callable[[BenchClient, str, bytes], Any] = BenchClient._decode_reply

    def guarded(client: BenchClient, operation: str, **fields: str | int) -> Any:
        # Even an unexpected change to the bind probe must never send take in this case.
        if operation not in ("hello", "reserve", "close"):
            raise ValidationError("Unexpected request before takeover")
        sent.append(operation)
        return request(client, operation, **fields)

    def observe(client: BenchClient, operation: str, reply: bytes) -> Any:
        result: Any = decode(client, operation, reply)
        if drop and operation == "reserve" and result == target.adapter:
            # Lose only a genuine acknowledgement. The normal transfer handler must retire this socket.
            raise timeout
        return result

    # Scope the two local faults and the no-take guard to this synchronous visit.
    with patch.object(BenchClient, "request", guarded), patch.object(BenchClient, "_decode_reply", observe), \
            patch.object(bench_service, "_probe_interface_binding", side_effect=unavailable):
        try:
            with open_radio(settings, config, target.route.source, target=target):
                raise ValidationError("Unexpected station takeover")
        except RadioCleanupError as error:
            error: RadioCleanupError
            cause: BaseException | None = error.__context__
            if (not drop or not isinstance(cause, InvalidSetup) or cause.__cause__ is not timeout
                    or sent != ["hello", "reserve"] or not error.route_verified):
                raise
        except InvalidSetup as failure:
            failure: InvalidSetup
            if drop or failure is not unavailable or sent != ["hello", "reserve", "close"]:
                raise


def scan(radio: BenchRadio, *, absences: int = 0) -> None:
    """Wait for a fresh match or require consecutive completed scans without a match."""
    deadline: float = time.monotonic() + SCAN_SECONDS
    consecutive: int = 0
    while True:
        remaining: float = deadline - time.monotonic()
        if remaining < 0.001:
            raise ValidationError("Could not verify hotspot state before the scan deadline")
        try:
            match: str | None = radio.scan(remaining)
        except ScanInterrupted:
            consecutive = 0
        else:
            if match is not None:
                if absences:
                    raise ValidationError("Setup hotspot still active. Wait for expiry before retrying")
                return
            consecutive += 1
            if consecutive == absences:
                return
        time.sleep(1)


class Validator:
    def __init__(
        self, directory: Path, log: EvidenceLog, output: Callable[[str], None], prompt: Callable[[str], str],
    ) -> None:
        self.directory: Path = directory
        self.log: EvidenceLog = log
        self.output: Callable[[str], None] = output
        self.prompt: Callable[[str], str] = prompt
        self.settings: Path = directory.parents[2] / "integration_tests" / ".test_results" / "secrets.json"
        self.stage: str = "service connection"
        self.radio_attempted: bool = False

    def note(self, message: str) -> None:
        self.log.write_line(message)
        self.output(message)

    def start(self, stage: str) -> None:
        self.stage = stage
        self.note(f"RUN   {stage}")

    def fail(self, reason: str) -> NoReturn:
        # Preserve the assertion even if a later cleanup error changes the overall verdict.
        self.note(f"FAIL  {reason}")
        raise CheckFailed(reason)

    def lan(self, config: DutConfig, target: RadioTarget) -> tuple[int, str]:
        """Check reachability without logging in. The service verifies its installed LAN target."""
        client: GatewayClient = GatewayClient(replace(config, gw_hostname=target.address), self.log, timeout=(3, 5))
        session: requests.Session
        with validation_session(client) as session:
            status: int = client.request(session, HttpMethod.GET, GatewayApi.AUTH).status_code
        if status not in (HttpStatus.C_200_OK, HttpStatus.C_401_UNAUTHORIZED, HttpStatus.C_403_FORBIDDEN):
            raise ValidationError(f"Unexpected LAN /auth status {status}")
        neighbor: str = BenchLan(config.gw_mac, lan_only=True).target(target.address)
        return status, neighbor

    def verify_lan(self, config: DutConfig, target: RadioTarget, before: tuple[int, str]) -> None:
        deadline: float = time.monotonic() + LAN_RECOVERY_SECONDS
        while True:
            radio_target(self.settings, config, previous=target)
            try:
                after: tuple[int, str] = self.lan(config, target)
            except GatewayConnectionError as error:
                error: GatewayConnectionError
                if time.monotonic() >= deadline:
                    raise ValidationError("Gateway did not return to the LAN") from error
                time.sleep(1)
                continue
            if after != before:
                raise ValidationError("Gateway LAN status or on-link neighbor changed")
            self.note("PASS  Original LAN route, on-link neighbor and /auth status restored")
            return

    def pre_take(self, config: DutConfig, target: RadioTarget) -> None:
        self.start("pre-take station baseline")
        verify_station: Callable[[], None] = station_verifier(config, target)
        stage: str
        drop: bool
        success: str
        for stage, drop, success in (
            ("pre-take simulated bind failure", False, "Bind failure followed by acknowledged close"),
            ("pre-take simulated lost reply", True, "Simulated lost reply reported as unverified"),
            ("pre-take reacquisition", False, "Fresh reservation of the same station and acknowledged close"),
        ):
            self.start(stage)
            self.radio_attempted = True
            try:
                pre_take_visit(self.settings, config, target, drop=drop)
            finally:
                try:
                    verify_station()
                finally:
                    radio_target(self.settings, config, previous=target)
            self.note(f"PASS  {success}. Station and LAN route unchanged")

    def initial_visit(self, config: DutConfig, target: RadioTarget, cancel: bool) -> None:
        self.start("cancellation" if cancel else "initial hotspot absence")
        simulated: KeyboardInterrupt = KeyboardInterrupt()
        radio: BenchRadio
        self.radio_attempted = True
        try:
            with open_radio(self.settings, config, target.route.source, target=target) as radio:
                scan(radio, absences=1)
                if cancel:
                    # Exercise context unwinding between exchanges, without signalling the operator's process.
                    raise simulated
        except KeyboardInterrupt as interrupt:
            interrupt: KeyboardInterrupt
            if interrupt is not simulated:
                raise
        self.note("PASS  Cancellation and radio cleanup" if cancel else "PASS  Hotspot absent and radio released")

    def check_hotspot(self, config: DutConfig, radio: BenchRadio) -> None:
        self.start("hotspot association and DHCP")
        scan(radio)
        radio.join()
        try:
            self.note("PASS  Associated with the setup hotspot and acquired a scoped lease")
            self.start("interface-bound HTTP and Gateway identity")
            client: GatewayClient = GatewayClient(replace(config, gw_hostname=SETUP_IP), self.log)
            session: requests.Session
            with validation_session(client) as session:
                radio.bind(session)
                response: requests.Response = client.request(session, HttpMethod.GET, GatewayApi.INFO)
                if response.status_code != HttpStatus.C_200_OK:
                    raise ValidationError(f"Expected HTTP 200 for /info.json, received {response.status_code}")
                info: dict[str, Any] = client.response_json(response, GatewayApi.INFO, dict)
                key: str
                expected: str
                for key, expected in (("DEVICE_ADDR", config.gw_mac), ("DEVICE_ID", config.gw_id)):
                    value: Any = info.get(key)
                    if not isinstance(value, str) or value.upper() != expected.upper():
                        raise ValidationError(f"Gateway {key} missing or different from .env")
                self.note("PASS  Both hotspot identities match .env")
                self.start("setup wizard and lease continuity")
                page: requests.Response = client.request(session, HttpMethod.GET, "/")
                if page.status_code != HttpStatus.C_200_OK:
                    self.fail(f"Expected HTTP 200 for the wizard, received {page.status_code}")
                if b"Ruuvi Gateway Setup Wizard" not in page.content:
                    self.fail("Setup wizard missing from the decoded page")
                if radio.client.request("lease") != radio.lease:
                    raise ValidationError("DHCP lease changed during the wizard request")
        finally:
            radio.leave()
        self.note("PASS  Setup wizard, stable DHCP lease and release")

    def hotspot(self, config: DutConfig, target: RadioTarget, before: tuple[int, str]) -> None:
        self.start("manual CONFIGURE step")
        if self.prompt("Short-press CONFIGURE once (~1 s), release, then press Enter. Ctrl+C cancels. ") != "":
            raise ValidationError("Expected an empty line to confirm CONFIGURE")
        self.start("fresh radio reservation")
        radio: BenchRadio
        verify_expiry: bool = False
        try:
            with open_radio(self.settings, config, target.route.source, target=target) as radio:
                verify_expiry = True
                self.check_hotspot(config, radio)
        except (KeyboardInterrupt, RadioCleanupError):
            # A real cancellation or uncertain restoration forbids another takeover.
            verify_expiry = False
            raise
        finally:
            if verify_expiry:
                # Recover even when a request, assertion or evidence write failed.
                self.recover(config, target, before)

    def recover(self, config: DutConfig, target: RadioTarget, before: tuple[int, str]) -> None:
        # No reservation or HTTP traffic during expiry. A fresh visit rechecks the entire pinned route.
        prior: str = self.stage
        self.stage = "hotspot expiry and LAN recovery"
        self.output(f"WAIT  Allowing {EXPIRY_SECONDS} s for natural hotspot expiry")
        time.sleep(EXPIRY_SECONDS)
        radio: BenchRadio
        try:
            with open_radio(self.settings, config, target.route.source, target=target) as radio:
                scan(radio, absences=2)
        except ValidationError:
            self.verify_lan(config, target, before)
            raise
        self.verify_lan(config, target, before)
        self.note("PASS  Two completed scans confirmed hotspot expiry and the station was released")
        self.stage = prior

    def run(self, case: str | None) -> None:
        self.start("service connection")
        check_connection()
        self.note("PASS  CRA socket protocol, acknowledged close and synthetic DHCP")
        if case is None:
            return

        self.start("local CRA configuration")
        env_path: Path = self.directory / ".env"
        try:
            config: DutConfig = load_dut_config(env_path)
        except (InvalidConfig, UnicodeDecodeError) as error:
            error: InvalidConfig | UnicodeDecodeError
            # The parser may quote an unknown key. Keep raw diagnostics in the private log.
            if isinstance(error.__cause__, FileNotFoundError):
                raise ValidationError(f"Missing {env_path}. Set up .env in this worktree") from error
            if isinstance(error.__cause__, OSError):
                raise ValidationError(f"Cannot read {env_path}. Check the file and permissions") from error
            raise ValidationError(f"Invalid {env_path}. See DUT configuration in README.md") from error
        if not config.wifi_ssid or len(config.wifi_ssid.encode()) > 31 or not config.wifi_ssid.isprintable():
            raise ValidationError("Set a printable 1–31 byte wifi_ssid and matching wifi_password in .env")
        if not int(config.gw_id.replace(":", ""), 16) or not int(config.gw_mac.replace(":", ""), 16):
            raise ValidationError("Set nonzero Gateway identities in .env")

        self.start("full service policy")
        client: BenchClient
        with bench_connection(assessment=config.gw_mac) as client:
            client.confirm("close")

        self.start("independent Gateway LAN route and baseline")
        target: RadioTarget = radio_target(self.settings, config)
        if target.route.gateway is not None:
            raise ValidationError("This validation requires a directly connected Gateway LAN")
        before: tuple[int, str] = self.lan(config, target)
        self.log.write("LAN BASELINE", {"target": target, "status": before[0], "neighbor": before[1]})
        if case in ("all", "pre-take"):
            self.pre_take(config, target)
            self.verify_lan(config, target, before)
            if case == "pre-take":
                return
        self.initial_visit(config, target, cancel=case != "hotspot")
        self.verify_lan(config, target, before)
        if case != "cancel":
            self.hotspot(config, target, before)


def main(
    argv: list[str] | None = None, *, directory: Path = HERE,
    output: Callable[[str], None] = print, prompt: Callable[[str], str] = input,
) -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode: argparse._MutuallyExclusiveGroup = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="check the installed service without contacting the Gateway")
    mode.add_argument("--live", action="store_true", help="exercise the dedicated radio and Gateway")
    parser.add_argument("--case", choices=("all", "pre-take", "cancel", "hotspot"),
                        help="select a live case (default all). Pre-take checks three reservations without takeover")
    args: argparse.Namespace = parser.parse_args(argv)
    if args.check and args.case:
        parser.error("--case requires --live")
    if not sys.platform.startswith("linux") or os.geteuid() == 0:
        output("ERROR Run as the ordinary Linux bench operator")
        return 2
    if args.live and args.case not in ("pre-take", "cancel") and not sys.stdin.isatty():
        output("ERROR The CONFIGURE step requires an interactive terminal")
        return 2

    try:
        mask: int = os.umask(0o077)
        try:
            log: EvidenceLog = ValidationLog.create(directory / "logs", "validate_bench_service_client")
        finally:
            os.umask(mask)
        validator: Validator = Validator(directory, log, output, prompt)
        verdict: str = "ERROR"
        try:
            output(f"Results in {log.path}")
            validator.run((args.case or "all") if args.live else None)
        except CheckFailed:
            validator.note("FAIL  Validation failed. Radio cleanup and LAN recovery succeeded.")
            verdict = "FAIL"
            return 1
        except (Exception, KeyboardInterrupt) as error:
            error: BaseException
            log.exception(error)  # noqa: TRY401 - EvidenceLog needs the exception to record the traceback.
            reason: str = str(error) if isinstance(error, ValidationError) else type(error).__name__
            if isinstance(error, RadioCleanupError):
                reason = "radio restoration unverified"
            elif isinstance(error, (KeyboardInterrupt, EOFError)):
                reason = "operator cancelled or input closed"
            validator.note(f"ERROR {validator.stage} failed ({reason}). See the private log.")
            if validator.radio_attempted:
                validator.note("Check the station and Gateway LAN. Allow any setup hotspot to expire before retrying.")
            return 2
        else:
            validator.note("PASS  Validation complete")
            verdict = "PASS"
            return 0
        finally:
            log.finish(verdict)
    except OSError as io_error:
        io_error: OSError
        output(f"ERROR Cannot record validation evidence ({type(io_error).__name__})")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
