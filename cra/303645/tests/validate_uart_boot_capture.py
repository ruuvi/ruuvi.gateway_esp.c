"""Validate the shared CRA UART transport on a dedicated Ruuvi Gateway."""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, cast

from lib.errors import InvalidSetup
from lib.evidence import EvidenceLog
from lib.serial_dut import SerialPort, SerialTransport, SerialVersions

HERE: Path = Path(__file__).resolve().parent
WINDOW_SECONDS: float = 30.0
ANSI: re.Pattern[str] = re.compile(r"\x1b\[[0-9;]*m")
ROM: re.Pattern[str] = re.compile(r"ets [A-Za-z]{3} +\d{1,2} \d{4} \d\d:\d\d:\d\d\n")
RESET: re.Pattern[str] = re.compile(
    r"\n*rst:0x[0-9a-fA-F]+ \([A-Z0-9_]+\)(?:,boot:0x[0-9a-fA-F]+ \([A-Z0-9_]+\))?\n",
)
APP: re.Pattern[str] = re.compile(r"^I \(\d+\) cpu_start:[ \t]+App version:[ \t]*\S[^\r\n]*\n", re.MULTILINE)
IDF: re.Pattern[str] = re.compile(r"^I \(\d+\) cpu_start:[ \t]+ESP-IDF:[ \t]*\S[^\r\n]*\n", re.MULTILINE)
NRF: re.Pattern[str] = re.compile(
    r"^I \(\d+\) (?i:nrf52fw):[ \t]+(?:\[[^]\r\n]+][ \t]+)?(?:###[ \t]+)?Firmware on nRF52:[ \t]*\S[^\r\n]*\n",
    re.MULTILINE,
)


class Step(Enum):
    CHECK = "check"
    BOOT = "boot capture"
    INTERRUPT = "simulated Ctrl+C"
    REOPEN = "reacquisition"


class ValidationError(InvalidSetup):
    """An operator-facing diagnostic containing only known, non-private text."""


class BootFailure(Exception):
    """Positive evidence of a restart or crash during the observation window."""


class SimulatedInterrupt(KeyboardInterrupt):
    """Distinguish the intentional callback interruption from an operator pressing Ctrl+C."""

    def __init__(self, console: str) -> None:
        super().__init__()
        self.console: str = console


class BootLog(EvidenceLog):
    """Remember exactly what capture saved in its finally block, including on cancellation."""

    console: str | None = None

    def write(self, label: str, value: Any = "") -> None:
        super().write(label, value)
        if label == "RAW BOOT CONSOLE" and isinstance(value, str):
            self.console = value


@dataclass(frozen=True)
class Adapter:
    port: SerialPort
    filesystem: int
    inode: int
    device: int


def discover(uart: SerialTransport) -> Adapter:
    try:
        port: SerialPort = uart.discover()
    except InvalidSetup as error:
        error: InvalidSetup
        raise ValidationError("Connect exactly one CH340 adapter for the dedicated Gateway") from error
    node: os.stat_result = os.stat(port.device)
    if not stat.S_ISCHR(node.st_mode) or not os.access(port.device, os.R_OK | os.W_OK):
        raise ValidationError("Check read/write access to the CH340 device and your dialout group membership")
    return Adapter(port, node.st_dev, node.st_ino, node.st_rdev)


def normalized(raw: str) -> str:
    return ANSI.sub("", raw).replace("\r\n", "\n").lstrip("\n")


def check_boot(raw: str) -> None:
    """Require complete startup records from one boot. The firmware versions are informational."""
    text: str = normalized(raw)
    if "DOWNLOAD_BOOT" in text or "waiting for download" in text:
        raise ValidationError("ESP32 entered download mode. Check reset wiring and restore normal boot")
    if "Guru Meditation" in text or "Rebooting..." in text:
        raise BootFailure("Crash or reboot reported during startup")
    if len(re.findall(r"^ets ", text, re.MULTILINE)) > 1 or len(re.findall(r"^rst:0x", text, re.MULTILINE)) > 1:
        raise BootFailure("Multiple boot banners or resets in one capture")
    banner: re.Match[str] | None = ROM.match(text)
    if banner is None:
        raise ValidationError("Missing or incomplete initial ESP32 ROM banner (ets)")
    reset: re.Match[str] | None = RESET.match(text, banner.end())
    if reset is None:
        raise ValidationError("Missing or incomplete reset record (rst:0x) after the ROM banner")
    label: str
    pattern: re.Pattern[str]
    for label, pattern in (("ESP32 application", APP), ("ESP-IDF", IDF), ("nRF52 firmware", NRF)):
        matches: list[str] = pattern.findall(text, reset.end())
        if not matches:
            raise ValidationError(f"Missing complete {label} startup record")
        if len(matches) > 1:
            raise BootFailure(f"Multiple {label} startup records in one capture")


def interrupt_after_startup(raw: str) -> bool:
    # Wait for the installed nRF52 version, which normally follows both cpu_start records.
    if NRF.search(normalized(raw)):
        raise SimulatedInterrupt(raw)
    return False


def capture(uart: SerialTransport, adapter: Adapter, log: BootLog, interrupt: bool) -> None:
    if discover(uart) != adapter:
        raise ValidationError("The selected CH340 changed before reset. Check the USB connection")
    interrupted: bool = False
    try:
        raw: str = uart.capture(
            adapter.port, log, duration=WINDOW_SECONDS, stop_when=interrupt_after_startup if interrupt else None,
        )
    except SimulatedInterrupt as event:
        event: SimulatedInterrupt
        if not interrupt:
            raise
        raw = event.console
        interrupted = True
    if log.console != raw:
        raise ValidationError("The saved console differs from the capture")
    if discover(uart) != adapter:
        raise ValidationError("The CH340 changed during capture")
    check_boot(raw)
    if interrupt and not interrupted:
        raise ValidationError("Capture did not interrupt at the startup checkpoint")


def run(
    steps: tuple[Step, ...], directory: Path, output: Callable[[str], None], prompt: Callable[[str], str],
) -> int:
    uart: SerialTransport = SerialTransport()
    adapter: Adapter | None = None
    index: int
    step: Step
    for index, step in enumerate(steps, 1):
        mask: int = os.umask(0o077)
        try:
            # EvidenceLog.create constructs cls but its return annotation is the base type.
            log: BootLog = cast(BootLog, BootLog.create(directory / "logs", "uart_boot"))
        finally:
            os.umask(mask)
        verdict: str = "ERROR"
        stage: str = "UART preflight"
        try:
            output(f"Results in {log.path}")
            log.write("STEP", f"{index}/{len(steps)} {step.value}")
            versions: SerialVersions = uart.preflight()
            log.write("TOOLS", versions)
            if adapter is None:
                stage = "CH340 discovery"
                adapter = discover(uart)
                output(f"PASS  esptool {versions.esptool}, pySerial {versions.pyserial}, CH340 {adapter.port.device}")
            log.write("ADAPTER", adapter)
            if step is not Step.CHECK:
                stage = "operator confirmation"
                output(f"RUN   {index}/{len(steps)} {step.value}. Keep CONFIGURE released. Wait for an idle Gateway.")
                if prompt(f"Type {adapter.port.device} to reboot the verified Gateway: ") != adapter.port.device:
                    raise ValidationError("Device path not confirmed. Reset cancelled")
                stage = step.value
                output("RUN   Reset and console capture at 115200 baud (up to 20 s reset and 30 s capture)")
                capture(uart, adapter, log, step is Step.INTERRUPT)
                message: str = "ROM banner, one reset, ESP32 application, ESP-IDF and nRF52 startup"
                log.write("BOOT CHECKS", message)
                output(f"PASS  {message}")
                if index == len(steps):
                    stage = "Gateway recovery"
                    if prompt("Confirm normal operation, LAN if used and unchanged settings. Type yes: ") != "yes":
                        raise ValidationError("Gateway recovery was not confirmed")
                    log.write_line("Operator confirmed normal Gateway operation and unchanged settings")
            verdict = "PASS"
        except BootFailure as failure:
            failure: BootFailure
            log.write("FAIL", str(failure))
            output(f"FAIL  {stage}. {failure}")
            verdict = "FAIL"
            output("Check Gateway recovery before another reset. No further captures will run.")
            return 1
        except (Exception, KeyboardInterrupt) as error:
            error: BaseException
            log.exception(error)  # noqa: TRY401 - EvidenceLog requires the exception for its private traceback.
            reason: str = str(error) if isinstance(error, ValidationError) else type(error).__name__
            if isinstance(error, (KeyboardInterrupt, EOFError)):
                reason = "Operator cancelled or input closed"
            elif stage == "UART preflight":
                reason += ". Check the Python environment, esptool ROM API and reset timer"
            log.write("ERROR", f"{stage}. {reason}")
            output(f"ERROR {stage}. {reason}. See the private log.")
            if stage == step.value or stage == "Gateway recovery":
                output("Check Gateway recovery before another reset. No further captures will run.")
            return 2
        finally:
            log.finish(verdict)
        output(f"PASS  {step.value}")
    output("PASS  Validation complete")
    return 0


def main(
    argv: list[str] | None = None, *, directory: Path = HERE,
    output: Callable[[str], None] = print, prompt: Callable[[str], str] = input,
) -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode: argparse._MutuallyExclusiveGroup = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="check tools and CH340 access without opening the port")
    mode.add_argument("--live", action="store_true", help="confirm each Gateway reboot and capture startup")
    parser.add_argument("--case", choices=("repeat", "cancel"),
                        help="capture three boots (default) or interrupt after startup and capture a fresh boot")
    args: argparse.Namespace = parser.parse_args(argv)
    if args.check and args.case:
        parser.error("--case requires --live")
    if not sys.platform.startswith("linux") or os.geteuid() == 0:
        output("ERROR Run as the ordinary Linux bench operator")
        return 2
    if args.live and not sys.stdin.isatty():
        output("ERROR Live resets require an interactive terminal")
        return 2
    steps: tuple[Step, ...] = (Step.CHECK,)
    if args.live:
        steps = (Step.INTERRUPT, Step.REOPEN) if args.case == "cancel" else (Step.BOOT,) * 3
    try:
        return run(steps, directory, output, prompt)
    except OSError as error:
        error: OSError
        output(f"ERROR Cannot record UART evidence ({type(error).__name__})")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
