"""Exercise the installed full bench service as an ordinary operator on a dedicated Linux host."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import time
from ipaddress import IPv4Address
from pathlib import Path
from typing import NamedTuple

import configure_assessment as assessment
import configure_radio as radio
import configure_radio_service as service
from configure_evidence import Config, Mismatch, Missing, identity, json_object, require

HERE = Path(__file__).resolve().parent
CASES = ("hotspot", "cancel", "monitor", "disconnect", "stop")
TRANSIENT = (Missing, OSError, ValueError, subprocess.SubprocessError)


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


def snapshot(cfg: Config) -> Baseline:
    require(not assessment.MONITOR_PATH.exists(), "wpsmon0 already exists")
    require(radio.adapter_exists(cfg.adapter), "saved wifi_adapter is absent. Reconnect the dedicated USB adapter")
    radio.station_frequencies(cfg.adapter)
    station = radio.Radio(radio.RadioConfig(cfg.adapter, cfg.hotspot, cfg.ssid), lambda _: None)
    return Baseline(socket.if_nametoindex(cfg.adapter), station.link_up(), station.check_station(), station.routing())


def check_restoration(cfg: Config, baseline: Baseline) -> None:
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
    print("PASS  Station, NetworkManager, routes and monitor cleanup", flush=True)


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
    print("PASS  wpsmon0 on the reference channel and reserved radio", flush=True)


def stop_worker(channel: socket.socket, pid: int, unit: str, automatic: bool) -> None:
    require(instance(pid) == unit, "service instance changed")
    if automatic:
        radio.command("systemctl", "--no-ask-password", "stop", unit, timeout=135)
    else:
        print("Within two minutes, run this command in a second terminal as the administrator",
              f"\n  sudo systemctl stop {unit}", flush=True)
    channel.settimeout(120)
    require(channel.recv(1) == b"", "expected service shutdown")
    deadline = time.monotonic() + 125
    while True:
        status = radio.command("systemctl", "show", "--property=ActiveState,Result", unit).splitlines()
        require("Result=success" in status and "ActiveState=failed" not in status,
                "systemd reported a failed service stop")
        if "ActiveState=inactive" in status:
            return
        require(time.monotonic() < deadline, "service did not finish shutting down")
        time.sleep(1)

def get(interface: str, source: str, address: str, path: str) -> tuple[int, bytes]:
    """Use a direct, interface-bound connection without cookies, proxies or redirects."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as channel:
        channel.settimeout(5)
        channel.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
        channel.bind((source, 0))
        channel.connect((address, 80))
        connection = http.client.HTTPConnection(address)
        connection.sock = channel
        connection.request("GET", path, headers={"Connection": "close"})
        with connection.getresponse() as response:
            body = response.read(1024 * 1024 + 1)
            require(len(body) <= 1024 * 1024, "unexpectedly large HTTP response")
            return response.status, body


def lan(cfg: Config) -> tuple[str, str, str, int]:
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
    status, _ = get(route["dev"], route["prefsrc"], address, "/auth")
    require(status in (200, 401, 403), "unexpected Gateway LAN access response")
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


def hotspot(client: service.RadioClient, cfg: Config, cancel: bool) -> None:
    before = lan(cfg)
    require(client.call("take") is True, "adapter takeover failed")
    require(scan(client, time.monotonic() + 55) is None, "hotspot already active")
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
    point = scan(client, time.monotonic() + 55, present=True)
    lease = client.join(point)
    status, raw = get(cfg.adapter, lease, radio.SETUP_IP, "/info.json")
    require(status == 200, "hotspot identity request failed")
    info = json_object(raw)
    identity(info.get("DEVICE_ADDR"), cfg.mac)
    identity(info.get("DEVICE_ID"), cfg.device_id)
    status, page = get(cfg.adapter, lease, radio.SETUP_IP, "/")
    require(status == 200 and b"Ruuvi Gateway Setup Wizard" in page, "missing setup wizard")
    require(client.call("lease") == lease, "DHCP lease changed")
    client.leave()
    print("PASS  Setup DHCP, Gateway identity and wizard. Waiting 65 s for natural expiry.", flush=True)
    time.sleep(65)
    require(scan(client, time.monotonic() + 55, absences=2) is None, "hotspot still visible")
    deadline = time.monotonic() + 55
    while True:
        try:
            after = lan(cfg)
            break
        except (OSError, subprocess.SubprocessError, http.client.HTTPException) as error:
            if time.monotonic() >= deadline:
                raise Missing("Gateway LAN did not recover") from error
            time.sleep(1)
    require(after == before, "Gateway LAN access changed")


def exercise(cfg: Config, case: str, automatic: bool) -> None:
    client = service.RadioClient.connect()
    with client.channel:
        if case == "stop":
            pid = worker_pid(client.channel)
            unit = instance(pid)
        negotiate(client, cfg)
        client.reserve(cfg)
        if case in ("hotspot", "cancel"):
            hotspot(client, cfg, case == "cancel")
        else:
            monitor(client, cfg)
            if case == "stop":
                stop_worker(client.channel, pid, unit, automatic)
                return
            if case == "disconnect":
                return  # Context exit drops the socket without a close request.
        client.close()


def run(args: argparse.Namespace) -> None:
    require(os.geteuid() != 0, "run as the ordinary bench operator")
    cfg = configuration(HERE)
    check_installation()
    client = service.RadioClient.connect()
    with client.channel:
        instance(worker_pid(client.channel))
        negotiate(client, cfg)
        client.close()
    print(f"PASS  Installed files, socket, systemd instance, synthetic DHCP and assessment v{assessment.VERSION}",
          flush=True)
    baseline = snapshot(cfg)
    print("PASS  Dedicated USB adapter idle and routes clear", flush=True)
    if not args.live:
        if args.guide_dir is not None:
            guide(args.guide_dir, cfg, live=False)
            print("PASS  DOC-008 browser launch", flush=True)
        return
    if args.case in ("all", "hotspot"):
        require(sys.stdin.isatty(), "the CONFIGURE step needs an interactive terminal")
    for case in CASES if args.case == "all" else (args.case,):
        print(f"RUN   {case}", flush=True)
        require(snapshot(cfg) == baseline, "host changed since preflight")
        try:
            if case == "hotspot" and args.guide_dir is not None:
                guide(args.guide_dir, cfg, live=True)
            else:
                exercise(cfg, case, args.systemctl_stop)
        finally:
            check_restoration(cfg, baseline)
        service.check_access(dhcp=False)
        print(f"PASS  {case} and fresh socket connection", flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="check full installation and idle host without takeover")
    mode.add_argument("--live", action="store_true", help="use the dedicated USB adapter and test Gateway")
    parser.add_argument("--case", choices=("all", *CASES), default="all", help="select a live case (default all)")
    parser.add_argument("--guide-dir", type=Path, help="trusted DOC-008 integration_tests directory for the "
                        "browser probe or full hotspot case")
    parser.add_argument("--systemctl-stop", action="store_true",
                        help="stop this session via preauthorized systemctl instead of prompting the administrator")
    args = parser.parse_args(argv)
    if args.check and (args.case != "all" or args.systemctl_stop):
        parser.error("--case and --systemctl-stop require --live")
    if args.guide_dir is not None and args.case not in ("all", "hotspot"):
        parser.error("--guide-dir requires --check or the hotspot case")
    if args.systemctl_stop and args.case not in ("all", "stop"):
        parser.error("--systemctl-stop requires the stop case")
    try:
        run(args)
    except KeyboardInterrupt:
        print("CANCELLED  Verify host and Gateway recovery.", file=sys.stderr)
        return 2
    except (Missing, Mismatch) as error:
        print(f"FAIL  {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, EOFError, subprocess.SubprocessError, http.client.HTTPException) as error:
        # Do not print private configuration, network responses or failed subprocess arguments.
        print(f"FAIL  {type(error).__name__}. Check the settings, bench tools and service journal.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
