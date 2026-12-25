"""Offline UART validator tests using SerialTransport with fake ROM, USB, clock and console I/O."""

from __future__ import annotations

import io
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import validate_uart_boot_capture as validator
from lib.errors import InvalidSetup
from lib.serial_dut import Esp32Rom, SerialConnection, SerialPort, SerialTransport, SerialVersions

PORT: SerialPort = SerialPort("/dev/ttyUSB8", 0x1A86, 0x7523)
ROM: str = "ets Jul 29 2019 12:21:46\r\n\r\n"
RESET: str = "rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\r\n"
APP: str = "\x1b[0;32mI (241) cpu_start: App version:     v1.2.3\x1b[0m\r\n"
IDF: str = "I (242) cpu_start: ESP-IDF:        v4.2.5\r\n"
NRF: str = "I (3210) nRF52Fw: [main/1] ### Firmware on nRF52: v4.5.6\r\n"
BOOT: str = ROM + RESET + "I (11) boot: ESP-IDF v4.0.3 2nd stage bootloader\r\n" + APP + IDF + NRF
PRIVATE: str = "private-fixture-data"


class StartupTests(unittest.TestCase):
    def test_complete_colored_and_plain_records(self) -> None:
        validator.check_boot(BOOT)
        plain: str = BOOT.replace(NRF, "I (31) nrf52fw: Firmware on nRF52: v1.0.0\n")
        validator.check_boot("\n" + plain.replace("\r\n", "\n"))
        self.assertFalse(validator.interrupt_after_startup(BOOT[:-1]))
        with self.assertRaises(validator.SimulatedInterrupt):
            validator.interrupt_after_startup(BOOT)

    def test_truncated_missing_or_unrelated_output_is_inconclusive(self) -> None:
        text: str
        message: str
        for text, message in (
            ("", "ROM banner"), (BOOT[1:], "ROM banner"), ("late\n" + BOOT, "ROM banner"),
            (BOOT.replace(RESET, ""), "reset record"), (ROM + "rst:0x1", "reset record"),
            (BOOT.replace(APP, ""), "ESP32 application"),
            (BOOT.replace(IDF, ""), "ESP-IDF"),
            (BOOT.replace("cpu_start: App version:", "boot: App version:"), "ESP32 application"),
            (BOOT.replace("v4.2.5", ""), "ESP-IDF"),
            (BOOT.replace("Firmware on nRF52", "Firmware on FatFS"), "nRF52 firmware"),
            (BOOT[:-1], "nRF52 firmware"), (BOOT.replace(NRF, NRF.strip() + "\r"), "nRF52 firmware"),
            (ROM + "waiting for download\n", "download mode"),
            (BOOT.replace("SPI_FAST_FLASH_BOOT", "DOWNLOAD_BOOT"), "download mode"),
        ):
            with self.subTest(expected=message, length=len(text)), self.assertRaisesRegex(
                validator.ValidationError, message,
            ):
                validator.check_boot(text)

    def test_detects_restarts_even_after_successful_startup(self) -> None:
        extra: str
        for extra in (RESET, ROM, APP, IDF, NRF, "Guru Meditation Error", "Rebooting...", "rst:0x"):
            with self.subTest(extra=extra), self.assertRaises(validator.BootFailure):
                validator.check_boot(BOOT + extra)


class Bench:
    """Advance time only on reads. A second open before cleanup fails like an exclusive port."""

    def __init__(self) -> None:
        self.now: float = 0.0
        self.events: list[str] = []
        self.active: bool = False
        self.chunks: list[bytes] = []
        self.console: str = BOOT
        self.error: BaseException | None = None
        self.rom: mock.Mock = mock.Mock(spec=Esp32Rom)
        self.rom.read_mac.return_value = (0, 1, 2, 3, 4, 5)
        self.rom.hard_reset.side_effect = self.reset
        self.factory: mock.Mock = mock.Mock(return_value=self.rom)
        self.enumerate: mock.Mock = mock.Mock(return_value=[PORT])
        self.preflight: mock.Mock = mock.Mock(return_value=SerialVersions("4.8.1", "3.5"))
        self.uart: SerialTransport = SerialTransport(
            enumerate_fn=self.enumerate, open_fn=self.open_port, monotonic=lambda: self.now,
            preflight_fn=self.preflight, rom_loader=lambda _: self.factory,
        )

    def open_port(self, device: str, baud: int, timeout: float) -> SerialConnection:
        if self.active or (device, baud, timeout) != (PORT.device, 115200, 0.25):
            raise AssertionError("unexpected UART open")
        self.events.append("open")
        self.active = True
        connection: mock.Mock = mock.Mock(spec=SerialConnection)
        connection.read.side_effect = self.read
        connection.close.side_effect = self.close
        return connection

    def reset(self) -> None:
        self.events.append("reset")
        data: bytes = self.console.encode()
        # A complete line is only available on the second read.
        self.chunks = [data[:-1], data[-1:], PRIVATE.encode()]

    def read(self, size: int) -> bytes:
        if self.error is not None:
            raise self.error
        self.events.append("read")
        self.now += 10.0
        return self.chunks.pop(0)[:size]

    def close(self) -> None:
        self.events.append("close")
        self.active = False


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory: Path = Path(temp.name)
        self.output: list[str] = []
        self.bench: Bench = Bench()
        self.answers: list[str] = [PORT.device] * 3 + ["yes"]
        self.operator: int = 1001
        self.interactive: bool = True
        self.access: bool = True
        self.node: mock.Mock = mock.Mock(return_value=self.identity(3))
        self.prompt: mock.Mock = mock.Mock(side_effect=self.answer)

    @staticmethod
    def identity(inode: int) -> os.stat_result:
        return os.stat_result((stat.S_IFCHR | 0o660, inode, 19, 1, 0, 0, 0, 0, 0, 0))

    def answer(self, message: str) -> str:
        self.assertFalse(self.bench.active)
        self.bench.events.append("confirm" if PORT.device in message else "recovery")
        return self.answers.pop(0)

    def invoke(self, *args: str) -> int:
        host: mock.Mock = mock.Mock(wraps=os, R_OK=os.R_OK, W_OK=os.W_OK, stat=self.node)
        host.geteuid.return_value = self.operator
        host.access.return_value = self.access
        with mock.patch.object(validator, "SerialTransport", return_value=self.bench.uart), \
                mock.patch.object(validator, "os", host), \
                mock.patch.object(validator.sys, "platform", "linux"), \
                mock.patch.object(validator.sys, "stdin", mock.Mock(isatty=lambda: self.interactive)):
            result: int = validator.main(list(args), directory=self.directory,
                                         output=self.output.append, prompt=self.prompt)
        return result

    def logs(self) -> list[str]:
        paths: list[Path] = sorted((self.directory / "logs").glob("uart_boot_*.log"))
        path: Path
        for path in paths:
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
        return [path.read_text(encoding="utf-8") for path in paths]

    def test_check_never_opens_or_prompts(self) -> None:
        self.interactive = False
        self.assertEqual(0, self.invoke("--check"))
        self.bench.preflight.assert_called_once_with()
        self.bench.enumerate.assert_called_once_with()
        self.assertEqual([], self.bench.events)
        self.prompt.assert_not_called()
        self.assertIn("OVERALL VERDICT: PASS", self.logs()[0])
        self.assertIn(PORT.device, "\n".join(self.output))

    def test_live_requires_explicit_mode(self) -> None:
        args: tuple[str, ...]
        for args in ((), ("--liv",), ("--live", "--check"), ("--check", "--case", "cancel"), ("--case", "repeat")):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.invoke(*args)
        self.bench.preflight.assert_not_called()
        self.assertEqual([], self.logs())

    def test_root_and_unattended_live_mode_rejected_before_discovery(self) -> None:
        self.operator = 0
        self.assertEqual(2, self.invoke("--check"))
        self.assertEqual(2, self.invoke("--live"))
        self.operator = 1001
        self.interactive = False
        self.assertEqual(2, self.invoke("--live"))
        self.bench.enumerate.assert_not_called()
        self.assertEqual([], self.logs())

    def test_missing_and_ambiguous_adapters_are_never_opened(self) -> None:
        self.bench.enumerate.side_effect = [[], [PORT, SerialPort("/dev/ttyUSB9", 0x1A86, 0x7523)]]
        self.assertEqual(2, self.invoke("--check"))
        self.assertEqual(2, self.invoke("--live"))
        self.assertIn("exactly one CH340", "\n".join(self.output))
        self.assertEqual([], self.bench.events)

    def test_tool_error_is_private(self) -> None:
        self.bench.preflight.side_effect = InvalidSetup(PRIVATE)
        self.assertEqual(2, self.invoke("--live"))
        self.bench.enumerate.assert_not_called()
        self.assertNotIn(PRIVATE, "\n".join(self.output))
        self.assertIn(PRIVATE, self.logs()[0])

    def test_missing_access_blocks_reset(self) -> None:
        self.access = False
        self.assertEqual(2, self.invoke("--live"))
        self.assertIn("dialout", "\n".join(self.output))
        self.assertEqual([], self.bench.events)

    def test_unconfirmed_path_stops_before_reset(self) -> None:
        self.answers = ["/dev/ttyUSB0"]
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual(["confirm"], self.bench.events)
        self.assertIn("OVERALL VERDICT: ERROR", self.logs()[0])

    def test_input_closed_or_cancelled_stops_before_reset(self) -> None:
        self.prompt.side_effect = [EOFError(), KeyboardInterrupt()]
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual([], self.bench.events)
        self.assertIn("Operator cancelled", self.logs()[0])

    def test_same_device_name_replugged_during_prompt_blocks_open(self) -> None:
        self.node.side_effect = [self.identity(3), self.identity(4)]
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual(["confirm"], self.bench.events)
        self.assertIn("changed before reset", self.logs()[0])

    def test_usb_disappears_after_first_capture(self) -> None:
        self.bench.enumerate.side_effect = [[PORT], [PORT], []]
        self.assertEqual(2, self.invoke("--live"))
        self.assertFalse(self.bench.active)
        self.assertEqual(1, self.bench.events.count("open"))
        self.assertEqual(1, self.prompt.call_count)

    def test_replacement_after_capture_blocks_the_next_reset(self) -> None:
        self.node.side_effect = [self.identity(3), self.identity(3), self.identity(4)]
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual(1, self.prompt.call_count)
        self.assertIn("changed during capture", self.logs()[0])
        self.assertFalse(self.bench.active)

    def test_three_full_windows_are_individually_confirmed_closed_and_logged(self) -> None:
        self.assertEqual(0, self.invoke("--live"))
        cycle: list[str] = ["confirm", "open", "reset", "read", "read", "read", "close"]
        self.assertEqual(cycle * 3 + ["recovery"], self.bench.events)
        self.assertEqual(90.0, self.bench.now)
        self.assertEqual(3, self.bench.rom.connect.call_count)
        self.assertEqual(3, self.bench.rom.read_mac.call_count)
        self.assertEqual(3, self.bench.rom.hard_reset.call_count)
        self.assertEqual(7, self.bench.enumerate.call_count)
        self.assertEqual([], self.answers)
        self.assertEqual(0o700, stat.S_IMODE((self.directory / "logs").stat().st_mode))
        logs: list[str] = self.logs()
        self.assertEqual(3, len(logs))
        log: str
        for log in logs:
            self.assertIn("ESPTOOL RESET RESULT", log)
            self.assertIn("RAW BOOT CONSOLE: ets Jul", log)
            self.assertIn(PRIVATE, log)
            self.assertIn("OVERALL VERDICT: PASS", log)
        self.assertNotIn(PRIVATE, "\n".join(self.output))
        self.assertIn("PASS  Validation complete", self.output)

    def test_simulated_interrupt_records_partial_evidence_and_reopens(self) -> None:
        self.answers = [PORT.device, PORT.device, "yes"]
        self.assertEqual(0, self.invoke("--live", "--case", "cancel"))
        self.assertEqual([
            "confirm", "open", "reset", "read", "read", "close",
            "confirm", "open", "reset", "read", "read", "read", "close", "recovery",
        ], self.bench.events)
        first: str
        second: str
        first, second = self.logs()
        self.assertIn("Firmware on nRF52: v4.5.6", first)
        self.assertNotIn(PRIVATE, first)
        self.assertIn("OVERALL VERDICT: PASS", first)
        self.assertIn(PRIVATE, second)
        self.assertIn("OVERALL VERDICT: PASS", second)

    def test_real_ctrl_c_is_never_treated_as_expected_interruption(self) -> None:
        self.bench.error = KeyboardInterrupt()
        self.assertEqual(2, self.invoke("--live", "--case", "cancel"))
        self.assertEqual(["confirm", "open", "reset", "close"], self.bench.events)
        self.assertIn("OVERALL VERDICT: ERROR", self.logs()[0])

    def test_interruption_without_saved_evidence_blocks_reacquisition(self) -> None:
        with mock.patch.object(self.bench.uart, "capture", side_effect=validator.SimulatedInterrupt(BOOT)):
            self.assertEqual(2, self.invoke("--live", "--case", "cancel"))
        self.assertEqual(1, self.prompt.call_count)
        self.assertIn("saved console differs", self.logs()[0])
        self.assertNotIn("PASS  simulated Ctrl+C", self.output)

    def test_missing_callback_does_not_pass_cancellation(self) -> None:
        with mock.patch.object(validator, "interrupt_after_startup", return_value=False):
            self.assertEqual(2, self.invoke("--live", "--case", "cancel"))
        self.assertEqual(1, self.prompt.call_count)
        self.assertIn("did not interrupt", self.logs()[0])

    def test_missing_initial_rom_banner_stops_further_captures(self) -> None:
        self.bench.console = BOOT[3:]
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual(1, self.bench.events.count("reset"))
        self.assertIn("ROM banner", "\n".join(self.output))
        self.assertIn("OVERALL VERDICT: ERROR", self.logs()[0])

    def test_restart_is_a_failure_and_ends_the_run(self) -> None:
        self.bench.console = BOOT + RESET
        self.assertEqual(1, self.invoke("--live"))
        self.assertEqual(1, self.bench.events.count("reset"))
        self.assertIn("Multiple boot", "\n".join(self.output))
        self.assertIn("OVERALL VERDICT: FAIL", self.logs()[0])

    def test_reset_error_stops_the_run_before_console_read(self) -> None:
        self.bench.rom.read_mac.side_effect = TimeoutError(PRIVATE)
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual(["confirm", "open", "reset", "close"], self.bench.events)
        self.assertIn("ESPTOOL RESET RESULT", self.logs()[0])
        self.assertIn(PRIVATE, self.logs()[0])
        self.assertNotIn(PRIVATE, "\n".join(self.output))
        self.assertNotIn("RAW BOOT CONSOLE", self.logs()[0])

    def test_transport_error_closes_port_and_preserves_private_diagnostics(self) -> None:
        self.bench.error = OSError(PRIVATE)
        self.assertEqual(2, self.invoke("--live"))
        self.assertEqual(1, self.bench.events.count("close"))
        self.assertNotIn(PRIVATE, "\n".join(self.output))
        self.assertIn(PRIVATE, self.logs()[0])

    def test_unconfirmed_recovery_cannot_pass(self) -> None:
        self.answers[-1] = "no"
        self.assertEqual(2, self.invoke("--live", "--case", "repeat"))
        self.assertIn("OVERALL VERDICT: ERROR", self.logs()[-1])
        self.assertNotIn("PASS  Validation complete", self.output)

    def test_log_creation_failure_prevents_reset(self) -> None:
        with mock.patch.object(validator.BootLog, "create", side_effect=OSError(PRIVATE)):
            self.assertEqual(2, self.invoke("--live"))
        self.assertNotIn(PRIVATE, "\n".join(self.output))
        self.bench.preflight.assert_not_called()


if __name__ == "__main__":
    unittest.main()
