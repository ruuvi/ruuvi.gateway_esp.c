"""Exercise the installed full bench service as an ordinary operator on a dedicated Linux host."""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from ipaddress import IPv4Address
from pathlib import Path
from typing import NamedTuple, TextIO

import configure_assessment as assessment
import configure_radio as radio
import configure_radio_service as service
from configure_evidence import (
    Config,
    Lines,
    Mismatch,
    Missing,
    identity,
    json_object,
    require,
    uart_event,
)

HERE = Path(__file__).resolve().parent
CASES = ("hotspot", "cancel", "monitor", "disconnect", "stop")
TRANSIENT = (Missing, OSError, ValueError, subprocess.SubprocessError)

MAX_BODY = 1024 * 1024
MAX_UART_BYTES = 64 * 1024 * 1024


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def failure(error: BaseException) -> str:
    """Only the evidence exceptions carry messages intended for operators."""
    if isinstance(error, KeyboardInterrupt):
        return "cancelled by operator"
    if isinstance(error, (Missing, Mismatch)):
        return str(error)
    return f"{type(error).__name__}. Check settings, bench tools and service journal."


class Report:
    """Write only selected observations. Never copy command arguments or network payloads."""

    def __init__(self, log: TextIO):
        self.log = log
        self.started = time.monotonic()
        self.data = {"started_utc": utc(), "cases": [], "http": [], "uart": {"requested": False}}

    def note(self, message: str, *, error: bool = False) -> None:
        print(utc(), message, file=self.log, flush=True)
        try:
            print(message, file=sys.stderr if error else sys.stdout, flush=True)
        except OSError:
            # Keep the private record even if the operator's terminal disappears.
            pass

    @contextmanager
    def stage(self, name: str):
        start = time.monotonic()
        entry = {"name": name, "started_utc": utc(), "restoration": "not_run"}
        self.data["cases"].append(entry)
        self.note(f"RUN   {name}")
        try:
            yield entry
        except (Exception, KeyboardInterrupt) as error:
            entry["status"] = "cancelled" if isinstance(error, KeyboardInterrupt) else "failed"
            entry["error"] = failure(error)
            raise
        else:
            entry["status"] = "passed"
        finally:
            entry["duration_s"] = round(time.monotonic() - start, 3)

    def http(self, path: str, status: int, encoding: str, wire: int, decoded: int | None) -> None:
        case = self.data["cases"][-1]["name"] if self.data["cases"] else None
        self.data["http"].append({"at_utc": utc(), "case": case, "path": path, "status": status,
                                  "encoding": encoding, "wire_bytes": wire, "decoded_bytes": decoded})
        size = "unavailable" if decoded is None else str(decoded)
        self.note(f"HTTP  GET {path}  status={status} encoding={encoding} wire={wire} decoded={size}")


@contextmanager
def uart_port(device: str):
    """Linux 115200 8N1. Never transmit or pulse the ESP32 control lines individually."""
    require(re.fullmatch(r"/dev/ttyUSB[0-9]+", device), "set uart_port or supply the Gateway port after --uart")
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            saved = termios.tcgetattr(fd)
            # Linux can assert both on open. Clearing DTR first can pull EN low.
            fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS))
            control = saved[6][:]
            control[termios.VMIN], control[termios.VTIME] = 1, 0
            flags = termios.CLOCAL | termios.CREAD | termios.CS8
            termios.tcsetattr(fd, termios.TCSANOW, [0, 0, flags, 0, termios.B115200, termios.B115200, control])
        except BaseException:
            os.close(fd)
            raise
    except (OSError, termios.error) as error:
        raise Missing("cannot open or configure UART. Check the port, permissions and other readers") from error
    try:
        yield fd
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
        finally:
            os.close(fd)


@contextmanager
def capture_uart(device: str | None, folder: Path, report: Report):
    if device is None:
        yield
        return
    uart = report.data["uart"]
    uart.update(requested=True, bytes=0, restart_seen=False)
    stop = threading.Event()

    def record() -> None:
        lines = Lines()
        try:
            while not stop.is_set():
                if not select.select([fd], [], [], 0.1)[0]:
                    continue
                chunk = os.read(fd, 4096)
                require(chunk, "UART disconnected")
                require(uart["bytes"] + len(chunk) <= MAX_UART_BYTES, "UART capture size limit reached")
                stream.write(chunk)
                stream.flush()
                uart["bytes"] += len(chunk)
                for line in lines.feed(chunk):
                    event = uart_event(line, time.monotonic())
                    if event and event.name in ("restart", "erase"):
                        uart["restart_seen"] = True
        except Exception as error:  # noqa: BLE001 - never leak device data or let a reader failure pass.
            uart["error"] = failure(error)
            stop.set()

    with open(folder / "uart.log", "xb", opener=private_file) as stream, uart_port(device) as fd:
        report.note("UART  Recording raw data at 115200 baud. Keep uart.log private and CONFIGURE released.")
        reader = threading.Thread(target=record, name="bench-uart", daemon=True)
        reader.start()
        try:
            # Detect a driver-induced reset before reserving the radio.
            stop.wait(2)
            check_uart(report)
            yield
        finally:
            stop.set()
            reader.join(timeout=2)
            require(not reader.is_alive(), "UART capture did not stop")
    check_uart(report)
    require(uart["bytes"], "UART capture was empty. Check the port and Gateway logging")


def check_uart(report: Report) -> None:
    uart = report.data["uart"]
    if uart.get("error"):
        raise Missing("UART capture failed - " + uart["error"])
    require(not uart.get("restart_seen"), "Gateway restart or erase detected on UART")


def configuration(directory: Path) -> Config:
    try:
        return Config.parse(json_object((directory / ".test_results" / "secrets.json").read_bytes()))
    except (OSError, ValueError) as error:
        raise Missing("cannot read .test_results/secrets.json as JSON") from error


def check_installation() -> None:
    modules = ("configure_radio_service.py", "configure_radio.py", "configure_assessment.py", "configure_evidence.py")
    for directory, names in (("/usr/local/lib/ruuvi-bench", modules),
                             ("/etc/systemd/system", ("ruuvi-bench.socket", "ruuvi-bench@.service"))):
        for name in names:
            require((HERE / name).read_bytes() == (Path(directory) / name).read_bytes(),
                    f"installed {name} differs from this checkout")
    require(radio.command("systemctl", "is-active", "ruuvi-bench.socket").strip() == "active",
            "ruuvi-bench.socket is inactive")
    service.check_access(dhcp=False)
    service.check_access(dhcp=True)


def negotiate(client: service.RadioClient, cfg: Config) -> None:
    require(client.call("assessment", gw_mac=cfg.mac) == assessment.VERSION,
            "incompatible assessment protocol")


def worker_pid(channel: socket.socket) -> int:
    """Identify the sender of a fresh reply. SO_PEERCRED can identify the socket activator."""
    credentials = struct.Struct("iII")
    channel.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    try:
        service.send(channel, {"op": "hello"})
        data, ancillary, flags, _ = channel.recvmsg(service.MAX_PACKET, socket.CMSG_SPACE(credentials.size))
    finally:
        channel.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 0)
    require(not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) and json_object(data) == {"ok": service.VERSION},
            "invalid service identity reply")
    peers = [credentials.unpack(value) for level, kind, value in ancillary
             if (level, kind) == (socket.SOL_SOCKET, socket.SCM_CREDENTIALS) and len(value) == credentials.size]
    require(len(peers) == 1 and peers[0][0] > 1 and peers[0][1] == 0, "cannot identify the service worker")
    return peers[0][0]


def instance(pid: int) -> str:
    output = radio.command("systemctl", "show", "--no-pager", "--property=Id,ActiveState,MainPID",
                           "ruuvi-bench@*.service")
    matches = []
    for block in output.strip().split("\n\n"):
        fields = dict(row.split("=", 1) for row in block.splitlines())
        if fields.get("MainPID") == str(pid) and fields.get("ActiveState") == "active":
            matches.append(fields.get("Id", ""))
    require(len(matches) == 1 and re.fullmatch(r"ruuvi-bench@[a-zA-Z0-9_.:-]+\.service", matches[0]),
            "cannot uniquely identify this session's active systemd instance")
    return matches[0]


class Baseline(NamedTuple):
    ifindex: int
    up: bool
    autoconnect: str
    defaults: list


def snapshot(cfg: Config | radio.RadioConfig) -> Baseline:
    require(not assessment.MONITOR_PATH.exists(), "wpsmon0 already exists")
    require(radio.adapter_exists(cfg.adapter), "saved wifi_adapter is absent. Reconnect the dedicated USB adapter")
    radio.station_frequencies(cfg.adapter)
    station = radio.Radio(radio.RadioConfig(cfg.adapter, cfg.hotspot, cfg.ssid), lambda _: None)
    return Baseline(socket.if_nametoindex(cfg.adapter), station.link_up(), station.check_station(), station.routing())


def check_restoration(cfg: Config | radio.RadioConfig, baseline: Baseline) -> None:
    # EOF and SIGTERM can precede service cleanup. Never repair the host from the validator.
    deadline = time.monotonic() + 60
    while True:
        try:
            current = snapshot(cfg)
            for field in baseline._fields:
                require(getattr(current, field) == getattr(baseline, field), f"{field} changed")
            break
        except TRANSIENT as error:
            if time.monotonic() >= deadline:
                detail = str(error) if isinstance(error, Missing) else type(error).__name__
                raise Missing(f"HOST RESTORATION UNVERIFIED - {detail}. Inspect the host and journal") from error
            time.sleep(1)


def reference(client: service.RadioClient, cfg: Config) -> tuple[str, int]:
    require(client.call("refresh") is True, "reference refresh failed")
    rows = radio.command("nmcli", "-t", "-e", "no", "-f", "FREQ,BSSID,SSID", "device", "wifi", "list",
                         "ifname", cfg.adapter, "--rescan", "no")
    matches = set()
    for row in rows.splitlines():
        match = re.fullmatch(r"(\d+)(?: MHz)?:([0-9a-fA-F:]{17}):(.*)", row)
        if match and match[3] == cfg.ssid and 2412 <= int(match[1]) <= 2484:
            matches.add((assessment.unicast(match[2]), int(match[1])))
    require(len(matches) == 1, "expected one 2.4 GHz reference AP matching wifi_ssid")
    return matches.pop()


def scan(client: service.RadioClient, deadline: float, *, present: bool = False, absences: int = 1):
    consecutive = 0
    while time.monotonic() < deadline:
        try:
            point = client.scan(deadline)
        except radio.ScanFailure:
            consecutive = 0
        else:
            if point is not None:
                return point
            consecutive += 1
            if not present and consecutive == absences:
                return None
        time.sleep(1)
    raise Missing("could not confirm hotspot state before the scan deadline")


def monitor(client: service.RadioClient, cfg: Config) -> None:
    bssid, frequency = reference(client, cfg)
    require(client.call("take") is True, "adapter takeover failed")
    require(client.call("reference", bssid=bssid, frequency=frequency) is True, "reference rejected")
    require(scan(client, time.monotonic() + 45) is None, "wait for the setup hotspot to expire")
    require(client.call("monitor") is True, "monitor creation failed")
    info = radio.command("iw", "dev", assessment.MONITOR, "info")
    require(re.search(r"(?m)^\s*type monitor$", info)
            and re.search(rf"(?m)^\s*channel \d+ \({frequency} MHz\)", info)
            and assessment.phy(assessment.MONITOR) == assessment.phy(cfg.adapter),
            "wrong monitor type, channel or physical adapter")


def confirm_manual_stop(report: Report) -> None:
    # Never hold a worker or reserve the adapter while the operator is away.
    report.note("WAIT  Open a second terminal with sudo access for the manual stop.")
    try:
        while input("Ready to stop the test worker? Press Enter when ready or Ctrl+C to cancel. "):
            print("Leave the line empty and press Enter.", flush=True)
    except EOFError as error:
        raise Missing("input closed before the manual stop was confirmed") from error
    report.note("RUN   Preparing the monitor. Wait for the command for this session.")


def stop_worker(channel: socket.socket, pid: int, unit: str, automatic: bool) -> None:
    require(instance(pid) == unit, "service instance changed")
    if automatic:
        radio.command("systemctl", "--no-ask-password", "stop", unit, timeout=135)
    else:
        print("Run this command in the second terminal within two minutes",
              f"\n  sudo systemctl stop {unit}", flush=True)
    channel.settimeout(120)
    try:
        reply = channel.recv(1)
    except socket.timeout as error:
        if automatic:
            raise
        raise Missing("manual stop timed out after 120 seconds. Discard the old command and retry "
                      "with --live --case stop") from error
    require(reply == b"", "expected service shutdown")
    deadline = time.monotonic() + 125
    while True:
        status = radio.command("systemctl", "show", "--property=ActiveState,Result", unit).splitlines()
        require("Result=success" in status and "ActiveState=failed" not in status,
                "systemd reported a failed service stop")
        if "ActiveState=inactive" in status:
            return
        require(time.monotonic() < deadline, "service did not finish shutting down")
        time.sleep(1)


def decode_body(raw: bytes, encoding: str) -> bytes:
    if encoding == "identity":
        return raw
    require(encoding == "gzip", "unsupported HTTP content encoding")
    # Stop inflation as soon as output exceeds the bound, including high-ratio streams.
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        body = decoder.decompress(raw, MAX_BODY + 1)
    except zlib.error as error:
        raise Missing("invalid gzip response") from error
    require(len(body) <= MAX_BODY, "decoded HTTP response exceeds 1 MiB")
    require(decoder.eof and not decoder.unused_data, "truncated gzip response or unexpected trailing data")
    return body


def get(interface: str, source: str, address: str, path: str, report: Report) -> tuple[int, bytes]:
    """Use a direct, interface-bound connection without cookies, proxies or redirects."""
    require(path in ("/", "/auth", "/info.json"), "unexpected HTTP path")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as channel:
        channel.settimeout(5)
        channel.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
        channel.bind((source, 0))
        channel.connect((address, 80))
        connection = http.client.HTTPConnection(address)
        connection.sock = channel
        connection.request("GET", path, headers={"Connection": "close", "Accept-Encoding": "gzip, identity"})
        with connection.getresponse() as response:
            encoding = response.getheader("Content-Encoding", "identity").strip().lower()
            if encoding not in ("gzip", "identity"):
                encoding = "unsupported"
            raw = b""
            decoded = None
            try:
                raw = response.read(MAX_BODY + 1)
                require(len(raw) <= MAX_BODY, "HTTP response exceeds 1 MiB on the wire")
                if response.status != 200:
                    # LAN authentication can require credentials. Never interpret error pages as wizard HTML.
                    return response.status, b""
                require(not response.length, "truncated HTTP response")
                body = decode_body(raw, encoding)
                decoded = len(body)
                return response.status, body
            finally:
                report.http(path, response.status, encoding, len(raw), decoded)


def lan(cfg: Config, report: Report) -> tuple[str, str, str, int]:
    rows = radio.command("getent", "ahostsv4", cfg.host).splitlines()
    addresses = {IPv4Address(row.split()[0]) for row in rows if row.strip()}
    require(len(addresses) == 1, "expected one LAN address for gw_hostname")
    target = addresses.pop()
    require(target not in radio.SETUP_NET and not (target.is_loopback or target.is_multicast or target.is_unspecified),
            "invalid Gateway LAN address")
    address = str(target)
    route, = json.loads(radio.command("ip", "-j", "-4", "route", "get", address))
    require(route["dev"] not in ("lo", cfg.adapter) and route.get("type", "unicast") == "unicast"
            and not {"gateway", "via", "nexthops"} & route.keys(), "expected a separate, directly connected LAN")
    status, _ = get(route["dev"], route["prefsrc"], address, "/auth", report)
    require(status in (200, 401, 403), f"LAN /auth returned HTTP {status}")
    return address, route["dev"], route["prefsrc"], status


def guide(directory: Path, cfg: Config, *, live: bool) -> None:
    """Optional DOC-008 run from a trusted client checkout with its own virtual environment."""
    directory = directory.resolve()
    other = configuration(directory)
    require((other.adapter, other.mac, other.device_id, other.host, other.ssid) ==
            (cfg.adapter, cfg.mac, cfg.device_id, cfg.host, cfg.ssid), "DOC-008 bench settings differ")
    runner = directory / "configure_hotspot.py"
    python = directory / ".venv/bin/python"
    require(python.is_file() and runner.is_file(), "expected DOC-008 runner and .venv in --guide-dir")
    options = ["--live", "--uplink", "current", "--no-uart"] if live else ["--check-browser"]
    result = subprocess.run([str(python), "-E", "-B", str(runner), *options], cwd=directory, check=False)
    require(result.returncode == 0, "DOC-008 did not pass. Check the guide output and verify recovery")


def hotspot(client: service.RadioClient, cfg: Config, cancel: bool, report: Report) -> None:
    before = lan(cfg, report)
    require(client.call("take") is True, "adapter takeover failed")
    require(scan(client, time.monotonic() + 55) is None, "hotspot already active")
    check_uart(report)
    report.note("RUN   Simulating Ctrl+C at the prompt" if cancel else "WAIT  CONFIGURE button confirmation")
    try:
        if cancel:
            # Deliver a real Ctrl+C at the prompt without touching the Gateway.
            signal.raise_signal(signal.SIGINT)
            raise Missing("SIGINT was ignored")
        require(input("Short-press CONFIGURE once (~1 s), release, then press Enter. ") == "",
                "button press unconfirmed")
    except KeyboardInterrupt:
        if cancel:
            return
        client.close()
        raise
    check_uart(report)
    point = scan(client, time.monotonic() + 55, present=True)
    lease = client.join(point)
    report.note("PASS  Associated with the hotspot and acquired a DHCP lease")
    status, raw = get(cfg.adapter, lease, radio.SETUP_IP, "/info.json", report)
    require(status == 200, f"hotspot /info.json returned HTTP {status}")
    info = json_object(raw)
    identity(info.get("DEVICE_ADDR"), cfg.mac)
    identity(info.get("DEVICE_ID"), cfg.device_id)
    report.note("PASS  Gateway identity")
    status, page = get(cfg.adapter, lease, radio.SETUP_IP, "/", report)
    require(status == 200, f"setup wizard GET / returned HTTP {status}")
    require(b"Ruuvi Gateway Setup Wizard" in page, "missing setup wizard in decoded HTML")
    require(client.call("lease") == lease, "DHCP lease changed")
    client.leave()
    report.note("PASS  Setup wizard and DHCP release. Waiting 65 s for natural expiry.")
    time.sleep(65)
    require(scan(client, time.monotonic() + 55, absences=2) is None, "hotspot still visible")
    deadline = time.monotonic() + 55
    while True:
        try:
            after = lan(cfg, report)
            break
        except (OSError, subprocess.SubprocessError, http.client.HTTPException) as error:
            if time.monotonic() >= deadline:
                raise Missing("Gateway LAN did not recover") from error
            time.sleep(1)
    require(after == before, "Gateway LAN access changed")
    report.note("PASS  Hotspot expired and LAN access recovered")


def exercise(cfg: Config, case: str, automatic: bool, report: Report) -> None:
    client = service.RadioClient.connect()
    with client.channel:
        if case == "stop":
            pid = worker_pid(client.channel)
            unit = instance(pid)
        negotiate(client, cfg)
        client.reserve(cfg)
        if case in ("hotspot", "cancel"):
            hotspot(client, cfg, case == "cancel", report)
        else:
            monitor(client, cfg)
            report.note("PASS  wpsmon0 on the reference channel and reserved radio")
            if case == "stop":
                report.note("WAIT  Stopping this systemd worker" if automatic else "WAIT  Manual systemd stop")
                stop_worker(client.channel, pid, unit, automatic)
                return
            if case == "disconnect":
                return  # Context exit drops the socket without a close request.
        client.close()


def run(args: argparse.Namespace, folder: Path, report: Report) -> None:
    with report.stage("preflight"):
        cfg = configuration(HERE)
        check_installation()
        client = service.RadioClient.connect()
        with client.channel:
            instance(worker_pid(client.channel))
            negotiate(client, cfg)
            client.close()
        report.note(f"PASS  Installed files, socket, systemd instance, synthetic DHCP and assessment v{assessment.VERSION}")
        baseline = snapshot(cfg)
        report.note("PASS  Dedicated USB adapter idle and routes clear")
        if not args.live:
            if args.guide_dir is not None:
                guide(args.guide_dir, cfg, live=False)
                report.note("PASS  DOC-008 browser launch")
            return
        if args.case in ("all", "hotspot"):
            require(sys.stdin.isatty(), "the CONFIGURE step needs an interactive terminal")

    device = cfg.port if args.uart == "" else args.uart
    with capture_uart(device, folder, report):
        for case in CASES if args.case == "all" else (args.case,):
            with report.stage(case) as result:
                if case == "stop" and not args.systemctl_stop:
                    confirm_manual_stop(report)
                check_uart(report)
                require(snapshot(cfg) == baseline, "host changed since preflight")
                try:
                    if case == "hotspot" and args.guide_dir is not None:
                        report.note("RUN   DOC-008 with the current uplink")
                        guide(args.guide_dir, cfg, live=True)
                    else:
                        exercise(cfg, case, args.systemctl_stop, report)
                except (Exception, KeyboardInterrupt) as error:
                    # Preserve the original failure even if restoration also fails.
                    result["session_error"] = failure(error)
                    raise
                finally:
                    result["restoration"] = "unverified"
                    check_restoration(cfg, baseline)
                    result["restoration"] = "verified"
                    report.note("PASS  Station, NetworkManager, routes and monitor cleanup")
                check_uart(report)
                service.check_access(dhcp=False)
                report.note(f"PASS  {case} and fresh socket connection")


def validate(args: argparse.Namespace) -> int:
    if os.geteuid() == 0:
        print("FAIL  Run as the ordinary bench operator", file=sys.stderr)
        return 1
    results = HERE / ".test_results" / "bench-service"
    require(not results.is_symlink() and not results.parent.is_symlink(), "unsafe validation results directory")
    results.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = results / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    folder.mkdir(mode=0o700)
    print(f"Results in {folder.relative_to(HERE)}", flush=True)
    with open(folder / "validation.log", "x", encoding="utf-8", opener=private_file) as log, \
            open(folder / "report.json", "x", encoding="utf-8", opener=private_file) as output:
        report = Report(log)
        report.data.update(mode="live" if args.live else "check", selection=args.case if args.live else "preflight",
                           guide=args.guide_dir is not None)
        report.data["uart"]["requested"] = args.uart is not None
        try:
            run(args, folder, report)
        except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 - redact and report every run failure.
            code = 2 if isinstance(error, KeyboardInterrupt) else 1
            report.data["error"] = failure(error)
        else:
            code = 0
        status = ("passed", "failed", "cancelled")[code]
        report.data.update(status=status, exit_code=code, finished_utc=utc(),
                           duration_s=round(time.monotonic() - report.started, 3))
        json.dump(report.data, output, indent=2)
        output.write("\n")
        output.flush()
        if code:
            label = "CANCELLED" if code == 2 else "FAIL"
            report.note(f"{label}  {report.data['error']}", error=True)
        else:
            report.note("PASS  Validation complete")
        return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="check full installation and idle host without takeover")
    mode.add_argument("--live", action="store_true", help="use the dedicated USB adapter and test Gateway")
    parser.add_argument("--case", choices=("all", *CASES), default="all", help="select a live case (default all)")
    parser.add_argument("--uart", nargs="?", const="", metavar="PORT",
                        help="privately capture raw UART during --live using /dev/ttyUSB<N> or saved uart_port")
    parser.add_argument("--guide-dir", type=Path, help="trusted DOC-008 integration_tests directory for the "
                        "browser probe or full hotspot case")
    parser.add_argument("--systemctl-stop", action="store_true",
                        help="stop this session via preauthorized systemctl instead of prompting the administrator")
    args = parser.parse_args(argv)
    if args.check and (args.case != "all" or args.systemctl_stop):
        parser.error("--case and --systemctl-stop require --live")
    if args.uart is not None and not args.live:
        parser.error("--uart requires --live")
    if args.guide_dir is not None and args.case not in ("all", "hotspot"):
        parser.error("--guide-dir requires --check or the hotspot case")
    if args.systemctl_stop and args.case not in ("all", "stop"):
        parser.error("--systemctl-stop requires the stop case")
    try:
        return validate(args)
    except KeyboardInterrupt:
        print("CANCELLED  Verify host and Gateway recovery.", file=sys.stderr)
        return 2
    except (OSError, Missing) as error:
        print(f"FAIL  Cannot save private validation results ({type(error).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
