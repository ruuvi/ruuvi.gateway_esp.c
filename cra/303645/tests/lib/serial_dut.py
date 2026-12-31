"""Injectable USB serial discovery and bounded ESP32 reset/console capture."""

from __future__ import annotations

import io
import math
import os
import runpy
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from importlib import import_module
from types import FrameType, ModuleType
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Protocol

from .errors import InvalidSetup

if TYPE_CHECKING:
    from serial.serialposix import Serial
from .evidence import EvidenceLog

CH340_VID: int = 0x1A86
UART_BAUD: int = 115200
ESPTOOL_BAUD: int = 460800
TOOL_VERSION_TIMEOUT: float = 10.0
RESET_TIMEOUT_SECONDS: float = 20.0
HARD_RESET_TIMEOUT_SECONDS: float = 2.0
CONNECT_ATTEMPTS: int = 3
MODULE_SOURCE: str = "Python module: esptool"


@dataclass(frozen=True)
class SerialPort:
    device: str
    vid: int | None
    pid: int | None


@dataclass(frozen=True)
class SerialVersions:
    esptool: str
    pyserial: str
    esptool_source: str = MODULE_SOURCE


@dataclass(frozen=True)
class SerialCommandResult:
    return_code: int | None
    stdout: str
    stderr: str


def _command_output(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="backslashreplace")
    return "" if value is None else value


class PortInfo(Protocol):
    @property
    def device(self) -> str: ...

    @property
    def vid(self) -> int | None: ...

    @property
    def pid(self) -> int | None: ...


class SerialConnection(Protocol):
    dtr: bool
    rts: bool
    timeout: float | None
    port: str | None

    def open(self) -> None: ...
    def reset_input_buffer(self) -> None: ...
    def read(self, size: int) -> bytes: ...
    def close(self) -> None: ...


class Esp32Rom(Protocol):
    def connect(self, mode: str, attempts: int) -> None: ...
    def read_mac(self) -> tuple[int, ...]: ...
    def hard_reset(self) -> None: ...


RomFactory = Callable[[SerialConnection, int], Esp32Rom]


def _load_rom(versions: SerialVersions) -> RomFactory:
    """Use the selected tool's Python API so it can share the open CH340 handle."""
    source: str = versions.esptool_source
    try:
        factory: RomFactory
        if source == MODULE_SOURCE:
            factory = import_module("esptool").ESP32ROM
        else:
            # ESP-IDF 4.2.5 ships a standalone Python file. Do not run its CLI.
            factory = runpy.run_path(source)["ESP32ROM"]
    except (AttributeError, ImportError, KeyError, OSError, SyntaxError, SystemExit, ValueError) as error:
        error: AttributeError | ImportError | KeyError | OSError | SyntaxError | SystemExit | ValueError
        raise InvalidSetup(
            f"Cannot load ESP32ROM from {source} for UART capture. Install requirements.txt in this interpreter."
        ) from error
    if not callable(factory):
        raise InvalidSetup(f"ESP32ROM is unavailable in {source}")
    return factory


def _check_reset_timer() -> None:
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        raise InvalidSetup("bounded UART boot capture requires the main thread on a POSIX host")
    if signal.getitimer(signal.ITIMER_REAL)[0] or signal.getsignal(signal.SIGALRM) is None:
        raise InvalidSetup("esptool reset requires an unused real-time interval timer")


@contextmanager
def _reset_deadline(deadline: float, phase: str) -> Iterator[None]:
    """Arm a fresh one-shot alarm for this phase, capped by the absolute reset deadline."""
    message: str = f"esptool reset timed out during {phase}"

    def expired(_signum: int, _frame: FrameType | None) -> None:
        raise InvalidSetup(message)

    previous: int | Callable[[int, FrameType | None], None] | None = signal.signal(signal.SIGALRM, expired)
    try:
        remaining: float = deadline - time.monotonic()
        if remaining <= 0:
            # A zero interval would disable the alarm and leave the operation unbounded.
            raise InvalidSetup(message)
        signal.setitimer(signal.ITIMER_REAL, remaining)
        yield
        if time.monotonic() >= deadline:
            raise InvalidSetup(message)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        if previous is not None:
            signal.signal(signal.SIGALRM, previous)


def _reset_rom(connection: SerialConnection, factory: RomFactory) -> None:
    deadline: float = time.monotonic() + RESET_TIMEOUT_SECONDS
    reserve: float = min(HARD_RESET_TIMEOUT_SECONDS, RESET_TIMEOUT_SECONDS / 2)
    rom: Esp32Rom | None = None
    exchange_complete: bool = False
    try:
        with _reset_deadline(deadline - reserve, "ROM exchange"):
            rom = factory(connection, UART_BAUD)
            rom.connect(mode="default_reset", attempts=CONNECT_ATTEMPTS)
            mac: tuple[int, ...] = rom.read_mac()
            if len(mac) != 6:
                raise InvalidSetup("invalid ESP32 read_mac result")
            print("MAC:", bytes(mac).hex(":"))
        exchange_complete = True
    finally:
        if rom is not None:
            # Even if the ROM alarm fired, try to leave the downloader within the original budget.
            try:
                with _reset_deadline(min(deadline, time.monotonic() + reserve), "hard_reset"):
                    rom.hard_reset()
            except (Exception, SystemExit, KeyboardInterrupt) as recovery_error:
                recovery_error: BaseException
                if exchange_complete:
                    raise
                # Keep the original exception (including Ctrl+C) and record the secondary failure.
                print(f"Recovery failed: {type(recovery_error).__name__}: {recovery_error}", file=sys.stderr)


def preflight_serial(
    importer: Callable[[str], ModuleType] = import_module,
    find_executable: Callable[[str], str | None] = shutil.which,
    run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> SerialVersions:
    """Check an imported esptool or a PATH executable without accessing hardware."""
    source: str = MODULE_SOURCE
    version: str
    try:
        esptool: ModuleType = importer("esptool")
        version = str(esptool.__version__)
    except ModuleNotFoundError as error:
        error: ModuleNotFoundError
        # Do not hide a broken installed package whose own dependency is missing.
        if error.name != "esptool":
            raise
        executable: str | None = find_executable("esptool") or find_executable("esptool.py")
        if executable is None:
            raise InvalidSetup(
                f"esptool is not importable by {sys.executable} and neither esptool nor esptool.py "
                "is on PATH; install requirements.txt in the test environment or expose ESP-IDF's esptool.py"
            ) from error
        try:
            completed: subprocess.CompletedProcess[str] = run_command(
                [executable, "version"], capture_output=True, text=True,
                timeout=TOOL_VERSION_TIMEOUT, check=True,
            )
        except (OSError, subprocess.SubprocessError) as command_error:
            command_error: OSError | subprocess.SubprocessError
            raise InvalidSetup(f"esptool version preflight failed for {executable}: {command_error}") from command_error
        lines: list[str] = completed.stdout.strip().splitlines()
        if not lines:
            raise InvalidSetup(f"esptool version command produced no version: {executable}")
        # esptool's version command prints the version on its last line; old releases
        # also print a banner first. No specific tool version is required.
        version = lines[-1].strip()
        source = executable
    serial: ModuleType = importer("serial")
    return SerialVersions(version, str(serial.__version__), source)


def enumerate_ports(importer: Callable[[str], ModuleType] = import_module) -> Iterable[PortInfo]:
    ports: ModuleType = importer("serial.tools.list_ports")
    return ports.comports()


def discover_serial_port(
    enumerate_fn: Callable[[], Iterable[PortInfo]] = enumerate_ports,
) -> SerialPort:
    observed: tuple[SerialPort, ...] = tuple(
        SerialPort(port.device, port.vid, port.pid) for port in enumerate_fn()
    )
    matches: tuple[SerialPort, ...] = tuple(port for port in observed if port.vid == CH340_VID)
    if len(matches) != 1:
        raise InvalidSetup(
            f"expected exactly one CH340 USB VID 0x{CH340_VID:04X}; "
            f"found {len(matches)} matches {matches!r}; enumerated ports: {observed!r}"
        )
    return matches[0]


def open_serial(
    port: str, baud: int, timeout: float,
    importer: Callable[[str], ModuleType] = import_module,
) -> SerialConnection:
    module: ModuleType = importer("serial")
    if os.name == "posix":
        import fcntl
        import termios

        posix_serial: type[Serial] = module.Serial

        class GatewaySerial(posix_serial, SerialConnection):
            _opened_once: bool = False

            def open(self) -> None:
                # esptool can retry an I/O failure by closing and reopening the port.
                if self._opened_once:
                    raise InvalidSetup("CH340 disconnected during reset. Cannot resume this boot capture.")
                super().open()
                self._opened_once = True

            def _set_lines(self, lines: int, active: bool) -> None:
                if self.fd is None:
                    raise InvalidSetup("CH340 serial descriptor unavailable")
                request: int = termios.TIOCMBIS if active else termios.TIOCMBIC
                try:
                    fcntl.ioctl(self.fd, request, struct.pack("I", lines))
                except OSError as error:
                    error: OSError
                    # pySerial and esptool can otherwise ignore ENOTTY or EINVAL.
                    raise InvalidSetup("cannot set CH340 DTR/RTS control lines") from error

            # pySerial 3.5 invokes these hooks in order before setting is_open.
            # Clearing DTR first while RTS is asserted can briefly pull EN low.
            def _update_dtr_state(self) -> None:
                if self.is_open:
                    self._set_lines(termios.TIOCM_DTR, self.dtr)
                else:
                    self._set_lines(termios.TIOCM_DTR | termios.TIOCM_RTS, False)

            def _update_rts_state(self) -> None:
                if self.is_open:
                    self._set_lines(termios.TIOCM_RTS, self.rts)

        connection: SerialConnection = GatewaySerial(port=None, baudrate=baud, timeout=timeout, exclusive=True)
    else:
        # Windows applies both inactive states in one SetCommState call.
        connection = module.Serial(port=None, baudrate=baud, timeout=timeout)
    connection.dtr = False
    connection.rts = False
    connection.port = port
    connection.open()
    return connection


class SerialTransport:
    def __init__(
        self,
        enumerate_fn: Callable[[], Iterable[PortInfo]] = enumerate_ports,
        open_fn: Callable[[str, int, float], SerialConnection] = open_serial,
        preflight_fn: Callable[[], SerialVersions] = preflight_serial,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        *,
        run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        python_executable: str = sys.executable,
        rom_loader: Callable[[SerialVersions], RomFactory] = _load_rom,
    ) -> None:
        self.enumerate_fn: Callable[[], Iterable[PortInfo]] = enumerate_fn
        self.open_fn: Callable[[str, int, float], SerialConnection] = open_fn
        self.preflight_fn: Callable[[], SerialVersions] = preflight_fn
        self.monotonic: Callable[[], float] = monotonic
        self.sleep: Callable[[float], None] = sleep
        self.run_command: Callable[..., subprocess.CompletedProcess[str]] = run_command
        self.python_executable: str = python_executable
        self.rom_loader: Callable[[SerialVersions], RomFactory] = rom_loader
        self._rom_factory: RomFactory | None = None
        self._versions: SerialVersions | None = None

    def preflight(self) -> SerialVersions:
        _check_reset_timer()
        versions: SerialVersions = self.preflight_fn()
        self._rom_factory = self.rom_loader(versions)
        self._versions = versions
        return versions

    def discover(self) -> SerialPort:
        return discover_serial_port(self.enumerate_fn)

    def reset(self, port: SerialPort, evidence: EvidenceLog) -> None:
        """Reset the ESP32 through esptool without opening a UART capture."""
        versions: SerialVersions = self._versions if self._versions is not None else self.preflight_fn()
        prefix: tuple[str, ...] = (
            (self.python_executable, "-m", "esptool")
            if versions.esptool_source == MODULE_SOURCE
            else (versions.esptool_source,)
        )
        command: tuple[str, ...] = prefix + (
            "--port", port.device, "--baud", str(ESPTOOL_BAUD),
            "--before", "default_reset", "--after", "hard_reset", "read_mac",
        )
        evidence.write("ESPTOOL RESET TOOL", versions)
        evidence.write("ESPTOOL RESET COMMAND", command)
        try:
            completed: subprocess.CompletedProcess[str] = self.run_command(
                list(command), capture_output=True, text=True, timeout=RESET_TIMEOUT_SECONDS, check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            error: OSError | subprocess.SubprocessError
            evidence.write("ESPTOOL RESET RESULT", SerialCommandResult(
                getattr(error, "returncode", None),
                _command_output(getattr(error, "stdout", None)),
                _command_output(getattr(error, "stderr", None)),
            ))
            raise InvalidSetup(f"esptool read_mac/reset failed for {port.device}: {error}") from error
        evidence.write("ESPTOOL RESET RESULT", SerialCommandResult(
            completed.returncode, completed.stdout, completed.stderr,
        ))
        if completed.returncode != 0:
            raise InvalidSetup(f"esptool read_mac/reset exited with status {completed.returncode} for {port.device}")

    def capture(
        self, port: SerialPort, evidence: EvidenceLog, duration: float = 30.0,
        *, stop_when: Callable[[str], bool] | None = None,
    ) -> str:
        """Open once, reset via esptool, then read the same UART without flushing it."""
        self._validate_duration(duration)
        if self._versions is None:
            self.preflight()
        else:
            _check_reset_timer()
        assert self._rom_factory is not None
        evidence.write("ESPTOOL RESET TOOL", self._versions)
        evidence.write("ESPTOOL RESET COMMAND", {
            "api": "ESP32ROM", "port": port.device, "baud": UART_BAUD, "attempts": CONNECT_ATTEMPTS,
            "sequence": ("default_reset", "read_mac", "hard_reset"),
        })
        with closing(self.open_fn(port.device, UART_BAUD, min(0.25, duration))) as connection:
            result: SerialCommandResult = self._reset_for_capture(connection, self._rom_factory, evidence)
            deadline: float = self.monotonic() + duration
            evidence.write("ESPTOOL RESET RESULT", result)
            return self._read_console(connection, evidence, deadline, stop_when)

    @staticmethod
    def _reset_for_capture(
        connection: SerialConnection, factory: RomFactory, evidence: EvidenceLog,
    ) -> SerialCommandResult:
        stdout: io.StringIO = io.StringIO()
        stderr: io.StringIO = io.StringIO()
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                _reset_rom(connection, factory)
        except (Exception, SystemExit, KeyboardInterrupt) as error:
            error: Exception | SystemExit | KeyboardInterrupt
            evidence.write("ESPTOOL RESET RESULT", SerialCommandResult(
                None, stdout.getvalue(), stderr.getvalue() + f"{type(error).__name__}: {error}",
            ))
            if isinstance(error, KeyboardInterrupt):
                raise
            raise InvalidSetup(f"esptool read_mac/reset failed: {error}") from error
        return SerialCommandResult(0, stdout.getvalue(), stderr.getvalue())

    def observe(
        self, port: SerialPort, evidence: EvidenceLog, duration: float = 30.0,
        *, stop_when: Callable[[str], bool] | None = None,
    ) -> str:
        """Observe without resetting. Use capture() when the first boot bytes matter."""
        self._validate_duration(duration)
        with closing(self.open_fn(port.device, UART_BAUD, min(0.25, duration))) as connection:
            return self._read_console(connection, evidence, self.monotonic() + duration, stop_when)

    @staticmethod
    def _validate_duration(duration: float) -> None:
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or duration <= 0):
            raise InvalidSetup("serial capture duration must be finite and positive")

    def _read_console(
        self, connection: SerialConnection, evidence: EvidenceLog, deadline: float,
        stop_when: Callable[[str], bool] | None,
    ) -> str:
        chunks: list[bytes] = []
        try:
            while True:
                remaining: float = deadline - self.monotonic()
                if remaining <= 0:
                    break
                connection.timeout = min(0.25, remaining)
                chunks.append(connection.read(4096))
                if stop_when is not None and stop_when(b"".join(chunks).decode("utf-8", errors="backslashreplace")):
                    break
        finally:
            evidence.write("RAW BOOT CONSOLE", b"".join(chunks).decode("utf-8", errors="backslashreplace"))
        return b"".join(chunks).decode("utf-8", errors="backslashreplace")
