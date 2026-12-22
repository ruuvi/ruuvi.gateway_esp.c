"""Offline service checks with local socket pairs, fake radios and no system changes."""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import configure_radio as radio
import configure_radio_service as service
from configure_evidence import Config, Missing

PRIVATE = "private-test-data"
CFG = Config.parse({
    "gw_hostname": "gateway.local", "gw_mac": "AA:BB:CC:DD:EE:FF", "gw_id": "01:23:45:67:89:AB:CD:EF",
    "ruuvi_tag": "CA:FE:00:00:00:01", "wifi_ssid": "private-ssid", "wifi_password": PRIVATE, "wifi_adapter": "wlan7",
})
STATION = radio.RadioConfig(CFG.adapter, CFG.hotspot, CFG.ssid)
REFERENCE_MAC = "02:00:00:00:00:01"
SETUP = radio.AccessPoint("02:00:00:00:00:02", "2412")
POLICY = service.Policy(CFG.adapter, CFG.hotspot[-4:])
RESERVE = {"op": "reserve", "adapter": CFG.adapter, "suffix": POLICY[1], "ssid": CFG.ssid}
LEASE = "10.10.0.7"


def fake_radio():
    station = Mock(spec=radio.Radio)
    station.lease = None
    station.close.return_value = []
    station.scan.return_value = SETUP

    def join(point):
        if point != SETUP:
            raise AssertionError("unexpected station target")
        station.lease = LEASE

    def leave():
        station.lease = None
        return True

    station.join.side_effect = join
    station.leave.side_effect = leave
    return station


@contextmanager
def connection(station, policy=POLICY):
    """Run both ends of the real bounded protocol without opening the installed system socket."""
    caller, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    caller.settimeout(2)

    def worker():
        with server:
            return service.serve(server, policy)

    with patch.object(radio, "Radio", return_value=station), ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(worker)
        try:
            yield service.RadioClient(caller), result
        finally:
            caller.close()
            result.result(timeout=2)


def prepare(client):
    client.reserve(CFG)
    client.call("take")


class PolicyTests(unittest.TestCase):
    def test_installed_modules_load_in_isolation_without_virtual_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("configure_radio_service.py", "configure_radio.py", "configure_evidence.py",
                         "configure_assessment.py"):
                shutil.copyfile(Path(__file__).with_name(name), Path(folder) / name)
            script = Path(folder) / "configure_radio_service.py"
            result = subprocess.run([sys.executable, "-I", "-S", "-B", str(script)], cwd="/",
                                    capture_output=True, text=True, timeout=5, check=False)
            self.assertEqual(1, result.returncode)
            self.assertEqual("Use --check for service access or --check-dhcp for offline tcpdump startup.",
                             result.stderr.strip())

    def test_policy_requires_one_root_controlled_adapter_and_one_gateway(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "policy"
            path.write_text("wlan7 EEFF\n")
            info = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_size=11)
            with patch.object(service, "POLICY", str(path)), patch.object(os, "fstat", return_value=info):
                self.assertEqual(POLICY, service.read_policy())
                for adapter in ("wlan7", "-"):
                    path.write_text(f"{adapter} {CFG.mac.lower()} gateway.local\n")
                    self.assertEqual(service.Policy(adapter, "EEFF", CFG.mac, "gateway.local"), service.read_policy())
                path.write_text(f"- {CFG.mac} gateway.local lan\n")
                self.assertEqual(service.Policy("-", "EEFF", CFG.mac, "gateway.local", lan_only=True),
                                 service.read_policy())
                for text in ("", "wlan7 *", "wlan7 eefF", "wlan7 EEFF extra", "-i EEFF", "../eth0 EEFF",
                             f"- {CFG.mac} gw all", f"wlan7 {CFG.mac} gw lan", f"- {CFG.mac} gw lan extra",
                             f"- {CFG.mac} --help", "wlan7 00:00:00:00:00:00 gw.local", "- EEFF"):
                    path.write_text(text)
                    with self.assertRaises(Missing):
                        service.read_policy()
                path.write_text("wlan7 EEFF\n")
                for mode, uid in ((0o666, 0), (0o620, 0), (0o600, 1234)):
                    info.st_mode, info.st_uid = stat.S_IFREG | mode, uid
                    with self.assertRaises(Missing):
                        service.read_policy()
            link = path.with_name("link")
            link.symlink_to(path)
            with patch.object(service, "POLICY", str(link)), self.assertRaises(OSError):
                service.read_policy()

    def test_client_checks_peer_before_disclosing_parameters(self):
        with patch.object(socket, "socket") as factory:
            channel = factory.return_value
            channel.getsockopt.return_value = struct.pack("iII", 1, 1000, 1000)
            with self.assertRaisesRegex(Missing, "peer"):
                service.RadioClient.connect()
            channel.connect.assert_called_once_with(service.SOCKET_PATH)
            channel.send.assert_not_called()
            channel.close.assert_called_once()
            channel.getsockopt.return_value = struct.pack("iII", 1, 0, 0)
            channel.send.side_effect = len
            channel.recv.return_value = b'{"ok":1}'
            with self.assertRaisesRegex(Missing, "version") as failure:
                service.RadioClient.connect()
            self.assertIn("sudo ./ruuvi-bench-service install", str(failure.exception))

    def test_missing_socket_and_denied_access_give_different_guidance(self):
        for error in (FileNotFoundError, ConnectionRefusedError, PermissionError):
            with self.subTest(error=error), patch.object(socket, "socket") as factory:
                channel = factory.return_value
                channel.connect.side_effect = error(PRIVATE)
                with self.assertRaises(Missing) as failure:
                    service.RadioClient.connect()
                message = str(failure.exception)
                self.assertNotIn(PRIVATE, message)
                self.assertEqual(error is PermissionError, "id -nG" in message)
                self.assertEqual(error is not PermissionError, "sudo ./ruuvi-bench-service install" in message)
                channel.send.assert_not_called()
                channel.close.assert_called_once()

    def test_other_socket_errors_do_not_imply_an_installation_or_permission_problem(self):
        with patch.object(socket, "socket") as factory:
            channel = factory.return_value
            channel.connect.side_effect = socket.timeout(PRIVATE)
            with self.assertRaisesRegex(Missing, "systemctl status ruuvi-bench.socket") as failure:
                service.RadioClient.connect()
            message = str(failure.exception)
            self.assertNotIn("install", message)
            self.assertNotIn("group", message)
            self.assertNotIn(PRIVATE, message)
            channel.close.assert_called_once()

    def test_check_and_close_do_not_even_discover_the_station(self):
        station = fake_radio()
        with connection(station) as (client, result):
            self.assertEqual(service.VERSION, client.call("hello"))
            client.close()
            self.assertTrue(result.result(timeout=2))
        self.assertFalse(station.mock_calls)

    def test_policy_and_untrusted_fields_fail_before_device_discovery(self):
        with patch.object(radio, "Radio") as factory:
            for changes in ({"adapter": ""}, {"adapter": "eth0"}, {"suffix": "FFAA"}, {"adapter": "--help"}, {"ssid": ""},
                            {"ssid": CFG.hotspot}, {"ssid": "x\ny"}, {"ssid": "z" * 32}, {"bssid": "invalid"},
                            {"bssid": "02:00:00:00:00:01"}, {"argv": ["ip"]}, {"password": "unexpected"}):
                with self.subTest(changes=changes), self.assertRaises(Missing):
                    service.Session(POLICY.adapter, POLICY.suffix).dispatch({**RESERVE, **changes})
            factory.assert_not_called()

    def test_reserve_forwards_only_radio_parameters(self):
        with patch.object(radio, "Radio", return_value=fake_radio()) as factory:
            session = service.Session(POLICY.adapter, POLICY.suffix)
            self.assertEqual(CFG.adapter, session.dispatch(RESERVE))
            cfg, = factory.call_args.args
            self.assertEqual(STATION, cfg)
            session.close()
        client = service.RadioClient(Mock())
        with patch.object(client, "call", return_value=CFG.adapter) as request:
            client.reserve(CFG)
            self.assertEqual(RESERVE, {"op": request.call_args.args[0], **request.call_args.kwargs})

    def test_rejects_invalid_packets_and_duplicate_fields(self):
        for data in (b'{', b'[]', b'{"op":"close","op":"hello"}',
                     b'{"op":"hello"}' + b' ' * service.MAX_PACKET, b'{"op":"arbitrary"}'):
            with self.subTest(data=data[:20]):
                station = fake_radio()
                with connection(station) as (client, result):
                    client.channel.sendall(data)
                    self.assertIn("error", service.receive(client.channel))
                    self.assertTrue(result.result(timeout=2))
                self.assertFalse(station.mock_calls)


ADDRESS = "192.0.2.10"
WIRED = "02:11:22:33:44:55"
DHCP_POLICY = service.Policy(CFG.adapter, "EEFF", CFG.mac, "gateway.local")
START = {"op": "dhcp_start", "gw_mac": CFG.mac, "ipv4": ADDRESS}
ROUTE = {"dst": ADDRESS, "dev": "eth0", "prefsrc": "192.0.2.20", "flags": []}
NEIGHBOR = {"dst": ADDRESS, "lladdr": WIRED, "state": ["REACHABLE"]}
LISTENING = b"tcpdump: listening on eth0, link-type EN10MB (Ethernet), snapshot length 262144 bytes\n"


def lookups(route=None, neighbors=None, addresses=None):
    return [f"{ADDRESS} STREAM gateway.local\n{ADDRESS} DGRAM\n" if addresses is None else addresses,
            json.dumps([ROUTE] if route is None else route),
            json.dumps([NEIGHBOR] if neighbors is None else neighbors)]


class DhcpTests(unittest.TestCase):
    def test_dhcp_check_uses_only_fixed_synthetic_input_in_the_service(self):
        header = bytes.fromhex("d4c3b2a1020004000000000000000000ffff000001000000")
        station = fake_radio()
        with connection(station, DHCP_POLICY) as (client, worker), \
                patch.object(service.RadioClient, "connect", return_value=client), \
                patch.object(shutil, "which", return_value="/usr/bin/tcpdump"), \
                patch.object(radio, "command") as lookup, patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, header, b"")
            service.check_access(dhcp=True)
            self.assertTrue(worker.result(timeout=2))
            lookup.assert_not_called()
            run.assert_called_once()
            command, = run.call_args.args
            self.assertNotIn("-i", command)
            self.assertEqual(["-r", "-"], command[4:6])
            self.assertEqual(header, run.call_args.kwargs["input"])
            self.assertEqual(5, run.call_args.kwargs["timeout"])
            self.assertFalse(station.mock_calls)

    def test_dhcp_check_rejects_radio_only_policy_and_caller_parameters(self):
        with patch.object(service, "check_dhcp_tool") as check:
            for policy, fields in ((POLICY, {}), (DHCP_POLICY, {"interface": "eth0"}),
                                   (DHCP_POLICY, {"file": "/tmp/trace"})):
                with self.subTest(fields=fields), connection(fake_radio(), policy) as (client, _), self.assertRaises(Missing):
                    client.call("dhcp_check", **fields)
            check.assert_not_called()

    def test_dhcp_check_rejects_failed_or_incomplete_tool_output(self):
        with patch.object(shutil, "which", return_value="/usr/bin/tcpdump"), patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, b"", b"Couldn't change to 'root': Operation not permitted")
            with self.assertRaisesRegex(Missing, "CAP_SETGID"):
                service.check_dhcp_tool()
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            with self.assertRaisesRegex(Missing, "expected empty Ethernet"):
                service.check_dhcp_tool()
            run.side_effect = subprocess.TimeoutExpired("tcpdump", 5)
            with self.assertRaisesRegex(Missing, "startup check failed"):
                service.check_dhcp_tool()

    def test_only_one_authenticated_identity_and_administrator_selected_target(self):
        with patch.object(radio, "command") as command:
            for request in ({"op": "dhcp_start"}, {**START, "gw_mac": "AA:11:22:33:EE:FF"},
                            {**START, "interface": "eth0"}, {**START, "filter": "udp"},
                            {**START, "argv": ["-i", "any"]}, {**START, "duration": 3600}):
                with self.subTest(request=request), self.assertRaises(Missing):
                    service.dhcp_target(DHCP_POLICY, request)
            with self.assertRaisesRegex(Missing, "installed policy"):
                service.dhcp_target(POLICY, START)
            command.assert_not_called()
        with patch.object(radio, "Radio") as station, self.assertRaisesRegex(Missing, "without radio support"):
            service.Session("-", "EEFF").dispatch({**RESERVE, "adapter": "-"})
        station.assert_not_called()

    def test_rejects_ambiguous_routed_unrelated_or_invalid_neighbors_before_launch(self):
        cases = [lookups(addresses=""), lookups(addresses="192.0.2.11 STREAM\n"),
                 lookups(addresses=f"{ADDRESS} STREAM\n192.0.2.11 STREAM\n"), lookups(route=[ROUTE, ROUTE]),
                 lookups(route=[{**ROUTE, "gateway": "192.0.2.1"}]), lookups(route=[{**ROUTE, "dev": "any"}]),
                 lookups(route=[{**ROUTE, "dev": CFG.adapter}]), lookups(route=[{**ROUTE, "dev": "--help"}]),
                 lookups(neighbors=[]), lookups(neighbors=[NEIGHBOR, NEIGHBOR]),
                 lookups(neighbors=[{**NEIGHBOR, "state": ["FAILED"]}]),
                 lookups(neighbors=[{**NEIGHBOR, "dev": "other"}]),
                 lookups(neighbors=[{**NEIGHBOR, "dst": "192.0.2.11"}])]
        cases.extend(lookups(neighbors=[{**NEIGHBOR, "lladdr": mac}]) for mac in
                     (None, CFG.mac, "01:22:33:44:55:66", "00:00:00:00:00:00", "invalid"))
        for rows in cases:
            with self.subTest(rows=rows), patch.object(radio, "command", side_effect=rows), \
                    patch.object(subprocess, "Popen") as launch, self.assertRaises(Missing):
                service.serve_dhcp(Mock(), DHCP_POLICY, START)
            launch.assert_not_called()

    @contextmanager
    def capture(self, *, banner=LISTENING, data=b"", tail=b"pcap", policy=DHCP_POLICY):
        """Synthetic tcpdump pipes and a real, local SEQPACKET session. No device or installed socket."""
        out, writer = os.pipe()
        err, diagnostic = os.pipe()
        station = fake_radio()
        process = MagicMock()
        process.__enter__.return_value = process
        process.poll.return_value = None
        process.returncode = 0
        process.communicate.return_value = (tail, b"2 packets captured\n0 packets dropped by kernel\n")
        with os.fdopen(out, "rb") as stdout, os.fdopen(err, "rb") as stderr, \
                os.fdopen(writer, "wb", buffering=0) as output, os.fdopen(diagnostic, "wb", buffering=0) as messages, \
                patch.object(radio, "command", side_effect=lookups()) as command, \
                patch.object(shutil, "which", return_value="/usr/bin/tcpdump"), \
                patch.object(subprocess, "Popen", return_value=process) as launch, \
                connection(station, policy) as (client, worker):
            process.stdout, process.stderr = stdout, stderr
            messages.write(banner)
            if data:
                output.write(data)
            yield client.channel, process, launch, command, worker

    def test_capture_protocol_uses_on_link_mac_and_returns_one_complete_binary_record(self):
        for policy in (DHCP_POLICY, DHCP_POLICY._replace(adapter="-")):
            with self.subTest(policy=policy), self.capture(policy=policy, tail=b"x" * 4000) as session:
                channel, process, launch, command, worker = session
                service.send(channel, {"op": "hello"})
                self.assertEqual({"ok": 3}, service.receive(channel))
                service.send(channel, START)
                self.assertEqual({"ok": {"interface": "eth0", "ethernet_mac": WIRED}}, service.receive(channel))
                process.terminate.assert_not_called()
                self.assertEqual([call("getent", "ahostsv4", "gateway.local"),
                                  call("ip", "-j", "-4", "route", "get", ADDRESS),
                                  call("ip", "-j", "-4", "neigh", "show", "to", ADDRESS, "dev", "eth0")],
                                 command.call_args_list)
                args, = launch.call_args.args
                self.assertEqual(["tcpdump", "-Z", "root", "-p", "-i", "eth0", "-n", "-s", "0", "-U",
                                  "-c", "64", "-w", "-"], args[:14])
                self.assertEqual(f"ip and ether broadcast and dst host 255.255.255.255 and ether src {WIRED} "
                                 "and udp and ((src port 68 and dst port 67) or (src port 67 and dst port 68))",
                                 " ".join(args[14:]))
                self.assertEqual(subprocess.PIPE, launch.call_args.kwargs["stdout"])
                self.assertNotIn(CFG.mac, args)
                service.send(channel, {"op": "dhcp_stop"})
                self.assertEqual({"ok": 4000}, service.receive(channel))
                self.assertEqual(b"x" * 4000, channel.recv(65537))
                self.assertTrue(worker.result(timeout=2))
                self.assertEqual(b"", channel.recv(1))
                process.terminate.assert_called_once()
                process.communicate.assert_called_once_with(timeout=5)

    def test_radio_reservation_excludes_capture_and_releases_on_error(self):
        station = fake_radio()
        with patch.object(service, "serve_dhcp") as start, connection(station, DHCP_POLICY) as (client, worker):
            prepare(client)
            service.send(client.channel, START)
            self.assertIn("error", service.receive(client.channel))
            self.assertTrue(worker.result(timeout=2))
            start.assert_not_called()
            station.close.assert_called_once()

    def test_capture_combines_streamed_data_and_final_flush_in_one_record(self):
        head, tail = b"streamed capture", b"last bytes at stop"
        received = Event()
        read = os.read

        def observe_read(fd, size):
            data = read(fd, size)
            if data == head:
                received.set()
            return data

        with self.capture(data=head, tail=tail) as (channel, process, _, _, worker), \
                patch.object(os, "read", side_effect=observe_read):
            service.send(channel, START)
            self.assertIn("ok", service.receive(channel))
            self.assertTrue(received.wait(timeout=2))
            process.terminate.assert_not_called()
            service.send(channel, {"op": "dhcp_stop"})
            self.assertEqual({"ok": len(head + tail)}, service.receive(channel))
            self.assertEqual(head + tail, channel.recv(65537))
            self.assertTrue(worker.result(timeout=2))
            self.assertEqual(b"", channel.recv(1))
            process.terminate.assert_called_once()

    def test_disconnect_invalid_stop_and_timeout_abort_and_reap(self):
        for request in (None, RESERVE, START, {"op": "dhcp_stop", "file": "/tmp"}, "timeout"):
            with self.subTest(request=request), patch.object(service, "DHCP_TIMEOUT", 0 if request == "timeout" else 60), \
                    self.capture() as (channel, process, _, _, worker):
                service.send(channel, START)
                self.assertIn("ok", service.receive(channel))
                if request is None:
                    channel.close()
                else:
                    if request != "timeout":
                        service.send(channel, request)
                    self.assertIn("error", service.receive(channel))
                self.assertTrue(worker.result(timeout=2))
                process.kill.assert_called_once()
                process.__exit__.assert_called_once()
                process.terminate.assert_not_called()

    def test_no_readiness_on_wrong_link_type_early_exit_or_missing_tool(self):
        with self.capture(banner=b"listening on eth0, link-type LINUX_SLL\n") as (channel, process, _, _, _), \
                patch.object(service.select, "select", side_effect=[([process.stderr], [], []), ([], [], [])]):
            service.send(channel, START)
            self.assertIn("readiness", service.receive(channel)["error"])
            process.kill.assert_called_once()
        with self.capture() as (channel, process, _, _, _):
            process.poll.return_value = 0
            service.send(channel, START)
            self.assertIn("readiness", service.receive(channel)["error"])
        with self.capture() as (channel, _, launch, _, _), patch.object(shutil, "which", return_value=None):
            service.send(channel, START)
            self.assertIn("tcpdump is missing", service.receive(channel)["error"])
            launch.assert_not_called()

    def test_installed_unit_supports_tcpdump_group_initialization_without_switching_uid(self):
        unit = Path(__file__).with_name("ruuvi-bench@.service").read_text()
        capabilities, = [line.partition("=")[2] for line in unit.splitlines() if line.startswith("CapabilityBoundingSet=")]
        self.assertEqual({"CAP_NET_ADMIN", "CAP_NET_RAW", "CAP_NET_BIND_SERVICE", "CAP_SETGID"},
                         set(capabilities.split()))
        self.assertIn("NoNewPrivileges=yes", unit.splitlines())
        self.assertIn("RestrictSUIDSGID=yes", unit.splitlines())

    def test_listener_failure_preserves_exit_cause_without_forwarding_arbitrary_stderr(self):
        for diagnostic, expected in (
            (b"Couldn't change to 'root' uid=0 gid=0: Operation not permitted", "CAP_SETGID"),
            (b"You don't have permission to capture on that device", "capture permission denied"),
            (b"No such device exists", "interface is absent or down"),
            (b"unexpected message", "check tcpdump"),
        ):
            banner = b"tcpdump: " + diagnostic + b" " + PRIVATE.encode() + b"\n"
            with self.subTest(diagnostic=diagnostic), self.capture(banner=banner) as session:
                channel, process, _, _, worker = session
                process.poll.return_value = 1
                service.send(channel, START)
                failure = service.receive(channel)["error"]
                self.assertIn("exit 1", failure)
                self.assertIn(expected, failure)
                self.assertNotIn(PRIVATE, failure)
                self.assertTrue(worker.result(timeout=2))
                process.terminate.assert_not_called()

    def test_only_complete_live_ethernet_readiness_for_the_selected_interface_is_accepted(self):
        process = Mock()
        process.poll.return_value = None
        with patch.object(service.select, "select", return_value=([1], [], [])), \
                patch.object(os, "read", side_effect=[LISTENING[:13], LISTENING[13:-1], b"\n"]) as read:
            service.wait_for_listener(process, "eth0")
            self.assertEqual(3, read.call_count)
        for banner in (LISTENING[:-1], LISTENING.replace(b"eth0", b"eth1"),
                       LISTENING.replace(b"EN10MB", b"EN10MB_OTHER"), b"not " + LISTENING):
            with self.subTest(banner=banner), patch.object(service.select, "select", return_value=([1], [], [])), \
                    patch.object(os, "read", side_effect=[banner, b""]), self.assertRaises(Missing):
                service.wait_for_listener(process, "eth0")
        with patch.object(service.select, "select", return_value=([], [], [])), \
                self.assertRaisesRegex(Missing, "no confirmation within 5s"):
            service.wait_for_listener(process, "eth0")

    def test_incomplete_or_excessive_capture_never_returns_partial_data(self):
        for problem in ("exit zero", "exit error", "timeout", "dropped", "packet limit", "oversized", "bad stop"):
            with self.subTest(problem=problem), self.capture() as (channel, process, _, _, worker):
                service.send(channel, START)
                self.assertIn("ok", service.receive(channel))
                if problem.startswith("exit"):
                    process.poll.return_value = 0 if problem == "exit zero" else 1
                elif problem == "timeout":
                    process.communicate.side_effect = subprocess.TimeoutExpired("tcpdump", 5)
                elif problem == "dropped":
                    process.communicate.return_value = (b"pcap", b"10 packets dropped by kernel\n")
                elif problem == "packet limit":
                    process.communicate.return_value = (b"pcap", b"64 packets captured\n0 packets dropped by kernel\n")
                elif problem == "oversized":
                    process.communicate.return_value = (b"x" * 65537, b"0 packets dropped by kernel\n")
                else:
                    process.returncode = 1
                service.send(channel, {"op": "dhcp_stop"})
                self.assertIn("error", service.receive(channel))
                self.assertTrue(worker.result(timeout=2))
                self.assertEqual(b"", channel.recv(1))
                if problem == "timeout":
                    process.kill.assert_called_once()


class LifecycleTests(unittest.TestCase):
    def test_idle_timeout_and_rejected_request_unwind_active_station(self):
        for last in (socket.timeout(), b'{"op":"exec"}', b'{"op":"reserve"}'):
            channel = Mock()
            channel.send.side_effect = len
            channel.recv.side_effect = [json.dumps(RESERVE).encode(), b'{"op":"take"}', last]
            station = fake_radio()
            with self.subTest(last=last), patch.object(radio, "Radio", return_value=station):
                self.assertTrue(service.serve(channel, POLICY))
                channel.settimeout.assert_called_once_with(900)
                station.take_adapter.assert_called_once()
                station.close.assert_called_once()

    def test_client_rejects_invalid_service_lease_and_unconfirmed_cleanup(self):
        channel = Mock()
        client = service.RadioClient(channel)
        for lease in ("10.10.0.1", "10.10.0.255", "192.0.2.1", "10.10.0.8/24", None):
            client.point = SETUP
            with self.subTest(lease=lease), patch.object(client, "call", return_value=lease), self.assertRaises(Missing):
                client.join(SETUP)
        with patch.object(client, "call", return_value=False), self.assertRaises(Missing):
            client.close()
        channel.close.assert_called_once()

    def test_scan_retries_cannot_reuse_an_old_target(self):
        station = fake_radio()
        station.scan.side_effect = [SETUP, radio.ScanFailure("aborted"), None]
        with connection(station) as (client, _):
            prepare(client)
            self.assertEqual(SETUP, client.scan(time.monotonic() + 55))
            with self.assertRaises(radio.ScanFailure):
                client.scan(time.monotonic() + 55)
            with self.assertRaises(Missing):
                client.join(SETUP)
            self.assertIsNone(client.scan(time.monotonic() + 55))
            with self.assertRaisesRegex(Missing, "fresh"):
                client.call("join")
        station.join.assert_not_called()
        station.close.assert_called_once()

    def test_no_unordered_operations_or_caller_chosen_target(self):
        station = fake_radio()
        with patch.object(radio, "Radio", return_value=station):
            session = service.Session(POLICY.adapter, POLICY.suffix)
            with self.assertRaises(Missing):
                session.dispatch({"op": "take"})
            session.dispatch(RESERVE)
            for request in (RESERVE, {"op": "join"}, {"op": "scan", "milliseconds": 10},
                            {"op": "take", "adapter": "other"}):
                with self.assertRaises(Missing):
                    session.dispatch(request)
            session.dispatch({"op": "take"})
            for request in ({"op": "take"}, {"op": "exec"}, {"op": "join", "bssid": SETUP.bssid},
                            {"op": "lease", "address": "10.10.0.2"}, {"op": "scan", "milliseconds": True},
                            {"op": "scan", "milliseconds": -1}, {"op": "scan", "milliseconds": 45001}):
                with self.assertRaises(Missing):
                    session.dispatch(request)
            station.scan.assert_not_called()
            session.dispatch({"op": "scan", "milliseconds": 10})
            with patch.object(service.time, "monotonic", return_value=session.scanned_at + 6), self.assertRaises(Missing):
                session.dispatch({"op": "join"})
            station.join.assert_not_called()
            session.close()

    def test_multiple_visits_share_one_reservation_and_restore_once(self):
        station = fake_radio()
        with connection(station) as (client, result):
            prepare(client)
            for _ in range(2):
                self.assertEqual(SETUP, client.scan(time.monotonic() + 8))
                self.assertEqual(LEASE, client.join(SETUP))
                self.assertEqual(LEASE, client.call("lease"))
                client.leave()
                self.assertIsNone(station.lease)
            client.close()
            self.assertTrue(result.result(timeout=2))
        station.reserve_adapter.assert_called_once()
        station.take_adapter.assert_called_once()
        self.assertEqual([call(SETUP), call(SETUP)], station.join.call_args_list)
        self.assertEqual(2, station.leave.call_count)
        station.close.assert_called_once()

    def test_client_disconnect_while_leased_forces_cleanup(self):
        station = fake_radio()
        with connection(station) as (client, result):
            prepare(client)
            point = client.scan(time.monotonic() + 8)
            if point is None:
                self.fail("expected setup station")
            client.join(point)
            client.channel.close()
            self.assertTrue(result.result(timeout=2))
        station.close.assert_called_once()

    def test_cleanup_failure_reaches_caller(self):
        station = fake_radio()
        station.close.return_value = ["NetworkManager or routing"]
        with connection(station) as (client, result):
            prepare(client)
            with self.assertRaisesRegex(Missing, "restoration"):
                client.close()
            self.assertFalse(result.result(timeout=2))
        station.close.assert_called_once()

    def test_command_errors_never_return_private_details(self):
        station = fake_radio()
        station.take_adapter.side_effect = subprocess.CalledProcessError(1, [PRIVATE])
        with connection(station) as (client, _):
            with self.assertRaises(Missing) as failure:
                prepare(client)
            self.assertNotIn(PRIVATE, str(failure.exception))
        station.close.assert_called_once()

    def test_missing_saved_device_stops_without_searching_for_replacements(self):
        with patch("socket.if_nametoindex", side_effect=OSError) as lookup, patch.object(radio, "command") as command:
            with self.assertRaisesRegex(Missing, "wifi_adapter.*ruuvi-bench-service install"):
                service.Session(POLICY.adapter, POLICY.suffix).dispatch(RESERVE)
            lookup.assert_called_once_with(CFG.adapter)
            command.assert_not_called()

    def test_replaced_device_cannot_be_modified_on_cleanup(self):
        station = radio.Radio(STATION, Mock())
        station.ifindex = 7
        with patch("socket.if_nametoindex", return_value=8), patch.object(radio, "command") as command:
            with self.assertRaisesRegex(Missing, "changed"):
                station.restore("yes", True, [])
            command.assert_not_called()


def bss(name, mac, age=124):
    return f"BSS {mac}(on wlan7)\n\tlast seen: {age} ms ago\n\tfreq: 2412\n\tSSID: {name}\n"


class RadioTests(unittest.TestCase):
    def test_scan_requires_reference_freshness_and_unique_exact_match(self):
        ref = bss(CFG.ssid, REFERENCE_MAC)
        point = bss(CFG.hotspot, SETUP.bssid)
        self.assertEqual(SETUP, radio.scan_result(ref + point, 1, STATION, REFERENCE_MAC))
        self.assertIsNone(radio.scan_result(ref + point.replace("EEFF", "eeff"), 1, STATION, REFERENCE_MAC))
        with self.assertRaises(Missing):
            radio.scan_result(ref + bss("", SETUP.bssid), 1, STATION, REFERENCE_MAC, SETUP.bssid)
        for raw in (point, "", ref + point * 2, ref + "scan aborted!", bss(CFG.ssid, REFERENCE_MAC, 9000),
                    bss(CFG.ssid, "02:00:00:00:00:07") + point, bss("other", REFERENCE_MAC) + point,
                    ref + bss(CFG.hotspot, SETUP.bssid, 9000)):
            with self.assertRaises(Missing):
                radio.scan_result(raw, 1, STATION, REFERENCE_MAC)

    def test_host_route_protection(self):
        radio.validate_routes([{"dst": "default", "dev": "eth0"}], CFG.adapter)
        for route in ({"dev": CFG.adapter, "dst": "default"}, {"dst": "10.10.0.0/24"},
                      {"dst": "10.0.0.0/8"}, {"dst": radio.SETUP_IP}):
            with self.assertRaises(Missing):
                radio.validate_routes([route], CFG.adapter)

    def test_cleanup_continues_after_error(self):
        owner = radio.Resources()
        restored = Mock()
        owner.resources.callback(owner.cleanup, "previous state", restored)
        owner.resources.callback(owner.cleanup, "lease", Mock(side_effect=OSError(PRIVATE)))
        self.assertEqual(["lease"], owner.close())
        restored.assert_called_once()

    def test_stuck_dhcp_is_killed_and_reaped(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("udhcpc", 3), 0]
        with self.assertRaises(Missing):
            radio.stop_dhcp(process)
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        process.stdout.close.assert_called_once()
        self.assertEqual(2, process.wait.call_count)


class Clock:
    def __init__(self):
        self.elapsed = 0.0

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


def netlink_attribute(kind, data):
    return struct.pack("=HH", len(data) + 4, kind) + data + b"\0" * (-len(data) % 4)


def netlink_reply(family, command, fields, *, sender=0, flags=0):
    header = struct.pack("=IHHIIBBH", 20 + len(fields), family, 0, 0, 0, command, 1, 0)
    return header + fields, [], flags, (sender, 0)


def scan_event(command, *, phy=1, interface=7, **options):
    fields = netlink_attribute(1, struct.pack("=I", phy)) + netlink_attribute(3, struct.pack("=I", interface))
    return netlink_reply(42, command, fields, **options)


class LinuxRadioTests(unittest.TestCase):
    """Exercise the Linux radio implementation with a simulated USB station and command recorder."""

    def setUp(self):
        self.commands = []
        self.managed = True
        self.busy = False
        self.log = Mock()
        self.replace(radio, "command", side_effect=self.shell)
        self.replace(socket, "if_nametoindex", return_value=7)
        self.clock = self.replace(radio, "time", new=Clock())
        path = self.replace(radio, "Path")
        device = path.return_value.__truediv__.return_value.__truediv__.return_value
        device.resolve.return_value.parts = ("/", "sys", "usb1", "device")
        self.lock = self.replace(socket, "socket").return_value
        self.station = radio.Radio(STATION, self.log)
        self.addCleanup(self.station.close)

    def replace(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def simulate_scan_events(self):
        # The group ID is deliberately above 32, and unrelated groups precede it.
        groups = b""
        for index, name in enumerate((b"config\0", b"scan\0"), 1):
            group = netlink_attribute(1, name) + netlink_attribute(2, struct.pack("=I", 50 + index))
            groups += netlink_attribute(index, group)
        fields = netlink_attribute(1, struct.pack("=H", 42)) + netlink_attribute(2, b"nl80211\0")
        self.family_reply = netlink_reply(16, 1, fields + netlink_attribute(0x8007, groups))
        self.started = scan_event(33)
        self.finished = scan_event(34)
        self.notifications = [self.started, self.finished]
        self.event_socket = self.replace(socket, "socket").return_value
        self.listener = self.event_socket.__enter__.return_value

        def request(packet, address):
            self.assertEqual((0, 0), address)
            self.assertEqual(struct.pack("=IHHIIBBHHH8s", 32, 16, 1, 1, 0, 3, 1, 0, 12, 2, b"nl80211"), packet)
            self.listener.recvmsg.side_effect = [self.family_reply, *self.notifications]
            return len(packet)

        self.listener.sendto.side_effect = request

    def reserve_radio(self):
        self.station.check_wifi()
        self.station.reserve_adapter()
        self.station.take_adapter()
        self.simulate_scan_events()

    def shell(self, *args, **_kwargs):
        self.commands.append(args)
        if args == ("ip", "-j", "-4", "route", "get", radio.SETUP_IP):
            return json.dumps([{"dev": CFG.adapter, "prefsrc": LEASE}])
        if args[:5] == ("ip", "-j", "-4", "route", "show"):
            return '[{"dst":"default","dev":"eth0"}]'
        if args[:3] == ("ip", "-j", "address"):
            return '[{"addr_info":[]}]'
        if args[:3] == ("ip", "-j", "link"):
            return '[{"flags":["UP"]}]'
        if args[:3] == ("nmcli", "device", "set"):
            self.managed = args[5] == "yes"
            return ""
        if args[:3] == ("nmcli", "-g", "GENERAL.STATE"):
            if self.busy:
                return "100 (connected)"
            return "30 (disconnected)" if self.managed else "10 (unmanaged)"
        if args[:3] == ("nmcli", "-g", "GENERAL.AUTOCONNECT"):
            return "no"
        if args == ("iw", "dev", CFG.adapter, "scan", "dump"):
            return bss(CFG.ssid, REFERENCE_MAC, age=0) + bss(CFG.hotspot, SETUP.bssid, age=0)
        if args == ("iw", "dev", CFG.adapter, "link") and not self.managed:
            return f"Connected to {SETUP.bssid} (on wlan7)\n\tSSID: {CFG.hotspot}\n\tfreq: {SETUP.frequency}\n"
        return {
            ("nmcli", "-t", "-e", "no", "-f", "DEVICE,TYPE,STATE", "device", "status"):
                f"{CFG.adapter}:wifi:disconnected\n",
            ("nmcli", "radio", "wifi"): "enabled",
            ("iw", "dev", CFG.adapter, "info"): "type managed\nwiphy 1\n",
            ("iw", "dev"): f"phy#1\n\tInterface {CFG.adapter}\n",
            ("iw", "phy", "phy1", "info"): "* 2412 MHz [1]\n* 2417 MHz [2] (disabled)\n",
            ("iw", "dev", CFG.adapter, "link"): "Not connected.",
        }.get(args, "")

    def test_busy_adapter_is_never_taken_over(self):
        self.busy = True
        self.station.check_wifi()
        with self.assertRaises(Missing):
            self.station.reserve_adapter()
        self.assertEqual([], self.station.close())
        self.assertFalse(any(args[:3] == ("nmcli", "device", "set") for args in self.commands))
        self.lock.close.assert_called_once()

    def test_ambiguous_or_wrong_radios_fail_preflight(self):
        with self.assertRaises(Missing):
            radio.station_frequencies("")
        with self.assertRaises(Missing):
            radio.station_frequencies("wlan42")
        with self.assertRaisesRegex(Missing, "multiple lab APs"):
            radio.find_reference_ap(bss(CFG.ssid, REFERENCE_MAC) + bss(CFG.ssid, SETUP.bssid), CFG.ssid)
        with self.assertRaisesRegex(Missing, "reference AP"):
            radio.find_reference_ap("", CFG.ssid)

    def test_scan_trigger_follows_subscription_and_respects_the_original_deadline(self):
        self.reserve_radio()
        self.listener.setsockopt.side_effect = lambda *_: self.clock.sleep(1)

        def checked_command(*args, **kwargs):
            if "trigger" in args:
                self.listener.setsockopt.assert_called_once_with(270, 1, 52)
                self.assertEqual(5, kwargs["timeout"])
            return self.shell(*args, **kwargs)

        self.replace(radio, "command", side_effect=checked_command)
        self.assertEqual(SETUP, self.station.scan(6))
        self.assertEqual(1, sum("trigger" in args for args in self.commands))
        self.event_socket.__exit__.assert_called_once()

    def test_subscription_failure_never_triggers_or_cycles_the_station(self):
        self.reserve_radio()
        self.listener.setsockopt.side_effect = OSError(PRIVATE)
        with self.assertRaisesRegex(radio.ScanFailure, "subscribe") as failure:
            self.station.scan(55)
        self.assertNotIn(PRIVATE, str(failure.exception))
        self.assertFalse(any("trigger" in args or "dump" in args for args in self.commands))
        self.assertFalse(self.station.cycle_between_scans)
        self.event_socket.__exit__.assert_called_once()

    def test_listener_rejects_late_incomplete_or_non_kernel_discovery(self):
        self.reserve_radio()
        for reply in (socket.timeout(), netlink_reply(16, 1, b""),
                      netlink_reply(16, 1, b"", sender=123), netlink_reply(2, 0, b"")):
            with self.subTest(reply=reply):
                self.family_reply = reply
                with self.assertRaises(radio.ScanFailure):
                    self.station.scan(0.5)
                self.listener.settimeout.assert_called_with(0.5)
        self.listener.setsockopt.assert_not_called()
        self.assertFalse(any("trigger" in args or "dump" in args for args in self.commands))
        self.assertFalse(self.station.cycle_between_scans)
        self.assertEqual(4, self.event_socket.__exit__.call_count)

    def test_missing_completion_cycles_only_the_reserved_link_on_retry(self):
        self.reserve_radio()
        self.notifications = [self.started, socket.timeout()]
        with self.assertRaisesRegex(radio.ScanFailure, "scan completion event"):
            self.station.scan(55)
        self.notifications = [self.started, self.finished]
        self.assertEqual(SETUP, self.station.scan(55))
        links = [args[4:] for args in self.commands if args[:3] == ("ip", "link", "set")]
        self.assertEqual([(CFG.adapter, "up"), (CFG.adapter, "down"), (CFG.adapter, "up")], links)
        self.assertEqual(1, self.commands.count(("iw", "dev", CFG.adapter, "scan", "dump")))
        self.assertEqual(2, self.event_socket.__exit__.call_count)

    def test_scan_events_ignore_other_interfaces_and_unrelated_notifications(self):
        self.reserve_radio()
        self.notifications = [scan_event(35, interface=6), self.started, scan_event(77),
                              scan_event(34, interface=8), self.finished]
        self.assertEqual(SETUP, self.station.scan(55))
        self.assertEqual(6, self.listener.recvmsg.call_count)
        self.assertEqual(1, self.commands.count(("iw", "dev", CFG.adapter, "scan", "dump")))

    def test_no_scan_dump_without_an_unambiguous_event_pair(self):
        self.reserve_radio()
        for pair in ([self.finished], [self.started, self.started], [self.started, scan_event(34, phy=3)],
                     [self.started, scan_event(35)], [self.started, scan_event(34, sender=123)],
                     [self.started, scan_event(34, flags=socket.MSG_TRUNC)],
                     [self.started, netlink_reply(42, 34, b"\0" * 4)]):
            with self.subTest(pair=pair):
                self.notifications = pair
                with self.assertRaises(radio.ScanFailure):
                    self.station.scan(55)
        self.assertNotIn(("iw", "dev", CFG.adapter, "scan", "dump"), self.commands)
        self.assertEqual(7, self.event_socket.__exit__.call_count)

    def test_missing_scan_start_closes_listener_without_using_cache(self):
        self.reserve_radio()
        self.notifications = [socket.timeout()]
        with self.assertRaisesRegex(radio.ScanFailure, "scan start event"):
            self.station.scan(6)
        self.listener.settimeout.assert_called_with(6)
        self.event_socket.__exit__.assert_called_once()
        self.assertNotIn(("iw", "dev", CFG.adapter, "scan", "dump"), self.commands)

    def test_slow_dump_is_read_twice_but_only_one_scan_is_triggered(self):
        self.reserve_radio()
        dump = ("iw", "dev", CFG.adapter, "scan", "dump")

        def slow_read(*args, **kwargs):
            result = self.shell(*args, **kwargs)
            if args == dump and self.commands.count(dump) == 1:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return result

        self.replace(radio, "command", side_effect=slow_read)
        self.assertEqual(SETUP, self.station.scan(55))
        self.assertEqual(2, self.commands.count(dump))
        self.assertEqual(1, sum("trigger" in args for args in self.commands))
        self.assertFalse(self.station.cycle_between_scans)

    def test_both_scan_reads_timing_out_does_not_count_as_absence(self):
        self.reserve_radio()

        def slow_dump(*args, **kwargs):
            if args[-1] == "dump":
                self.clock.sleep(kwargs["timeout"])
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return self.shell(*args, **kwargs)

        self.replace(radio, "command", side_effect=slow_dump)
        with self.assertRaisesRegex(radio.ScanFailure, "2s while reading the completed scan"):
            self.station.scan(5)
        self.assertEqual(5, self.clock.monotonic())
        self.assertFalse(self.station.cycle_between_scans)

    def test_scan_trigger_errors_are_descriptive_and_private(self):
        self.reserve_radio()
        failure = subprocess.TimeoutExpired([CFG.ssid], 18)

        def fail_trigger(*args, **kwargs):
            if "trigger" in args:
                raise failure
            return self.shell(*args, **kwargs)

        self.replace(radio, "command", side_effect=fail_trigger)
        with self.assertRaisesRegex(radio.ScanFailure, "18s while triggering"):
            self.station.scan(55)
        failure = subprocess.CalledProcessError(240, [CFG.ssid])
        with self.assertRaisesRegex(radio.ScanFailure, "status 240 while triggering"):
            self.station.scan(55)
        self.assertNotIn(CFG.ssid, str(self.log.call_args_list))
        self.assertNotIn(("iw", "dev", CFG.adapter, "scan", "dump"), self.commands)

    def test_scan_cannot_cycle_a_managed_station_or_an_active_lease(self):
        self.station.check_wifi()
        self.station.reserve_adapter()
        self.station.cycle_between_scans = True
        with self.assertRaises(Missing):
            self.station.scan(55)
        self.station.take_adapter()
        self.station.lease = LEASE
        with self.assertRaises(Missing):
            self.station.scan(55)
        self.assertFalse(any(args[:3] == ("ip", "link", "set") for args in self.commands))

    def simulate_restore_timeout(self, failures, *, applied=False, replaced=False):
        self.reserve_radio()
        restore = ("nmcli", "device", "set", CFG.adapter, "managed", "yes", "autoconnect", "no")
        attempts = Mock()

        def command(*args, **kwargs):
            if args == restore:
                attempts()
                if attempts.call_count <= failures:
                    if applied:
                        self.shell(*args)
                    if replaced:
                        self.replace(socket, "if_nametoindex", return_value=8)
                    raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return self.shell(*args, **kwargs)

        self.replace(radio, "command", side_effect=command)
        return attempts

    def test_network_manager_restore_retries_transient_timeout(self):
        attempts = self.simulate_restore_timeout(1)
        self.assertEqual([], self.station.close())
        self.assertEqual(2, attempts.call_count)
        self.assertTrue(self.managed)
        self.lock.close.assert_called_once()

    def test_network_manager_restore_verifies_late_success_without_repeating_change(self):
        attempts = self.simulate_restore_timeout(1, applied=True)
        self.assertEqual([], self.station.close())
        attempts.assert_called_once()
        self.assertTrue(self.managed)

    def test_network_manager_restore_retries_timed_out_state_read_without_rewriting_settings(self):
        attempts = self.simulate_restore_timeout(0)
        self.replace(self.station, "nm", side_effect=[subprocess.TimeoutExpired("nmcli", 5),
                                                      "30 (disconnected)", "no"])
        self.assertEqual([], self.station.close())
        attempts.assert_called_once()
        self.assertTrue(self.managed)

    def test_network_manager_late_success_still_requires_original_routes(self):
        attempts = self.simulate_restore_timeout(1, applied=True)
        self.replace(self.station, "routing", return_value=[])
        self.assertEqual(["NetworkManager or routing"], self.station.close())
        attempts.assert_called_once()
        self.assertTrue(self.managed)
        self.lock.close.assert_called_once()

    def test_network_manager_restore_timeout_never_retries_on_replacement(self):
        attempts = self.simulate_restore_timeout(1, replaced=True)
        self.assertEqual(["NetworkManager or routing"], self.station.close())
        attempts.assert_called_once()
        self.assertFalse(self.managed)
        self.lock.close.assert_called_once()

    def test_network_manager_restore_bounds_retries_and_reports_persistent_timeout(self):
        attempts = self.simulate_restore_timeout(10)
        self.assertEqual(["NetworkManager or routing"], self.station.close())
        self.assertEqual(3, attempts.call_count)
        self.assertFalse(self.managed)
        self.lock.close.assert_called_once()

    def test_dedicated_station_and_scoped_dhcp_lifecycle(self):
        self.reserve_radio()
        self.assertFalse(self.managed)
        self.lock.bind.assert_called_once_with("\0ruuvi-cra-wps-" + CFG.adapter)
        self.assertEqual(SETUP, self.station.scan(55))
        self.assertEqual(REFERENCE_MAC, self.station.reference_mac)
        self.assertIn(("iw", "dev", CFG.adapter, "scan", "trigger", "freq", "2412", "flush", "passive"),
                      self.commands)
        self.assertIn(("iw", "dev", CFG.adapter, "scan", "dump"), self.commands)
        self.event_socket.__exit__.assert_called_once()
        self.assertNotIn("nearby-name", str(self.log.call_args_list))
        client = self.replace(subprocess, "Popen").return_value
        client.poll.return_value = None
        client.returncode = 0
        self.replace(radio.select, "select", return_value=([client.stdout], [], []))
        self.replace(radio.os, "read", return_value=b"LEASE=10.10.0.7\n")
        self.replace(radio.tempfile, "TemporaryDirectory").return_value.__enter__.return_value = "/fake"
        self.station.join(SETUP)
        self.assertEqual("10.10.0.7", self.station.lease)
        self.assertTrue(self.station.leave())
        client.terminate.assert_called_once()
        for action in ("add", "del"):
            self.assertIn(("ip", "-4", "address", action, "10.10.0.7/32", "peer", "10.10.0.1/32",
                           "dev", CFG.adapter), self.commands)
        self.assertEqual([], self.station.close())
        self.assertTrue(self.managed)
        self.assertIn(("nmcli", "device", "set", CFG.adapter, "managed", "yes", "autoconnect", "no"), self.commands)
        self.lock.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
