"""Offline tests of assessment policy and acquisition. Only local socket pairs and fake tools."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path
from queue import Queue
from unittest.mock import MagicMock, Mock, call, patch

import configure_assessment as assessment
import configure_radio as radio
import configure_radio_service as service
from configure_evidence import Missing
from test_configure_radio_service import (
    ADDRESS,
    CFG,
    DHCP_POLICY,
    POLICY,
    ROUTE,
    SETUP,
    WIRED,
    connection,
    fake_radio,
    lookups,
    prepare,
)

REFERENCE = "02:11:22:33:44:33"
STATION = "02:11:22:33:44:44"
AP = {"bssid": REFERENCE, "frequency": 2437}
HOST = ROUTE["prefsrc"]
INFO = "wiphy 1\ntype monitor\nchannel 6 (2437 MHz), width: 20 MHz\n"
UDP = {"op": "udp", "phase": "full", "transport": "Ethernet", "link_mac": WIRED, "ipv4": ADDRESS}
NTP = {"op": "ntp", "link_mac": WIRED, "ipv4": ADDRESS, "host": HOST}
LAN_POLICY = service.Policy("-", DHCP_POLICY.suffix, CFG.mac, DHCP_POLICY.host, lan_only=True)


def upgrade(client):
    if client.call("hello") != 3 or client.call("assessment", gw_mac=CFG.mac) != 7:
        raise AssertionError("unexpected assessment protocol version")


def finished(code=0):
    process = MagicMock()
    process.__enter__.return_value = process
    process.poll.return_value = process.returncode = code
    return process


class MonitorTests(unittest.TestCase):
    @contextmanager
    def station(self):
        station = fake_radio()
        station.frequencies = ["2412", "2437"]
        station.wifi = CFG.adapter
        resources = radio.Resources()
        station.cleanup.side_effect = resources.cleanup
        station.close.return_value = resources.cleanup_errors
        with patch.object(Path, "exists", return_value=False), \
                patch.object(Path, "read_text", return_value="7\n"), \
                patch("socket.if_nametoindex", return_value=7) as index, \
                patch.object(radio, "command", return_value=INFO + "\t* monitor\n") as command:
            yield station, index, command

    def test_monitor_control_binary_frames_and_cleanup(self):
        data = b"\0" * 32768 + b"tail"

        def write(command, *, stdout, stderr, **_kwargs):
            self.assertEqual("dumpcap", command[0])
            self.assertEqual("wpsmon0", command[command.index("-i") + 1])
            self.assertIn("duration:6", command)
            self.assertEqual(f"(type mgt subtype probe-req and wlan addr2 {STATION}) or "
                             f"(type mgt subtype beacon and wlan addr2 {REFERENCE})",
                             command[command.index("-f") + 1])
            os.write(stdout.fileno(), data)
            os.write(stderr.fileno(), b"Packets received/dropped on interface 'wpsmon0': 123/0\n")
            return finished()

        with self.station() as (station, _, _), patch.object(subprocess, "Popen", side_effect=write), \
                connection(station, DHCP_POLICY) as (client, worker):
            upgrade(client)
            prepare(client)
            self.assertTrue(client.call("reference", **AP))
            client.call("scan", milliseconds=25000)
            self.assertTrue(client.call("monitor"))
            meta = client.call("capture", purpose="control", station=STATION)
            self.assertIn("123/0", meta["stderr"])
            self.assertEqual(len(data), meta["size"])
            self.assertEqual(data, client.channel.recv(32768) + client.channel.recv(32768))
            client.call("scan", milliseconds=5000, channel="2412")
            self.assertEqual({"channel": "2412"}, station.scan.call_args.kwargs)
            client.close()
            self.assertTrue(worker.result(timeout=2))
            station.change.assert_has_calls([call("ip", "link", "set", "dev", CFG.adapter, "down"),
                                             call("iw", "dev", CFG.adapter, "interface", "add", "wpsmon0",
                                                  "type", "monitor")])
            self.assertEqual(1, station.change.call_args_list.count(call("iw", "dev", "wpsmon0", "del")))
            station.close.assert_called_once()

    def test_no_upgrade_for_incomplete_policy_or_wrong_identity(self):
        for policy, identity in ((POLICY, CFG.mac), (DHCP_POLICY._replace(adapter="-"), CFG.mac),
                                 (DHCP_POLICY, WIRED)):
            with connection(fake_radio(), policy) as (client, _), self.assertRaises(Missing):
                client.call("assessment", gw_mac=identity)

    def test_reference_refresh_uses_only_reserved_station_before_takeover(self):
        with self.station() as (station, _, command), connection(station, DHCP_POLICY) as (client, _):
            upgrade(client)
            client.reserve(CFG)
            self.assertTrue(client.call("refresh"))
            command.assert_called_once_with("nmcli", "-t", "-f", "BSSID", "device", "wifi", "list",
                                            "ifname", CFG.adapter, "--rescan", "yes", timeout=35)
            station.take_adapter.assert_not_called()
            client.call("take")
            with self.assertRaises(Missing):
                client.call("refresh")
            command.assert_called_once()

    def test_no_monitor_without_reference_full_scan_or_after_lease(self):
        for state in ("v3", "no-scan", "short-scan", "leased"):
            with self.subTest(state=state), self.station() as (station, _, _), \
                    connection(station, DHCP_POLICY) as (client, _):
                if state != "v3":
                    upgrade(client)
                prepare(client)
                if state != "v3":
                    client.call("reference", **AP)
                if state == "short-scan":
                    client.call("scan", milliseconds=5000, channel="2412")
                if state == "leased":
                    client.call("scan", milliseconds=25000)
                    client.call("join")
                with self.assertRaises(Missing):
                    client.call("monitor")
                station.change.assert_not_called()

    def test_untrusted_monitor_inputs_fail_closed(self):
        with self.station() as (station, _, command):
            for args in (dict(AP, frequency=5200), dict(AP, bssid="ff:ff:ff:ff:ff:ff"),
                         dict(AP, bssid="invalid"), dict(AP, interface="other")):
                with self.assertRaises(Missing):
                    assessment.Monitor(station, dict(args, op="reference"))
            command.return_value = "wiphy 1\n"
            with self.assertRaisesRegex(Missing, "monitor mode"):
                assessment.Monitor(station, dict(AP, op="reference"))
            station.change.assert_not_called()

    def test_timed_out_monitor_add_requires_verified_absence(self):
        for present in (True, False):
            with self.subTest(present=present), self.station() as (station, index, _), \
                    connection(station, DHCP_POLICY) as (client, worker):
                upgrade(client)
                prepare(client)
                client.call("reference", **AP)
                client.call("scan", milliseconds=25000)
                station.change.side_effect = [None, subprocess.TimeoutExpired("iw", 5)]
                with patch.object(Path, "exists", side_effect=[False, present]):
                    service.send(client.channel, {"op": "monitor"})
                    reply = service.receive(client.channel)
                    self.assertIs(not present, reply["restored"])
                    self.assertIn("monitor creation timed out", reply["error"])
                    self.assertIs(not present, worker.result(timeout=2))
                index.assert_not_called()
                self.assertEqual([call("ip", "link", "set", "dev", CFG.adapter, "down"),
                                  call("iw", "dev", CFG.adapter, "interface", "add", "wpsmon0", "type", "monitor")],
                                 station.change.call_args_list)
                station.close.assert_called_once()

    def test_transient_monitor_index_failure_recovers_without_recreating_interface(self):
        with self.station() as (station, index, _), patch.object(assessment.time, "sleep"):
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            index.side_effect = [OSError("temporarily unavailable"), 7, 7, 7]
            monitor.start()
            monitor.remove()
            monitor.remove()
            add = call("iw", "dev", CFG.adapter, "interface", "add", "wpsmon0", "type", "monitor")
            self.assertEqual(1, station.change.call_args_list.count(add))
            self.assertEqual(1, station.change.call_args_list.count(call("iw", "dev", "wpsmon0", "del")))

    def test_cleanup_can_verify_monitor_after_startup_lookups_fail(self):
        with self.station() as (station, index, _), patch.object(assessment.time, "sleep"):
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            index.side_effect = OSError("temporarily unavailable")
            with self.assertRaisesRegex(Missing, "monitor interface index"):
                monitor.start()
            self.assertEqual(3, index.call_count)
            station.change.reset_mock()
            index.side_effect = None
            monitor.remove()
            station.change.assert_called_once_with("iw", "dev", "wpsmon0", "del")

    def test_persistent_monitor_index_failure_reports_unverified_restoration(self):
        with self.station() as (station, index, _), patch.object(assessment.time, "sleep"), \
                connection(station, DHCP_POLICY) as (client, worker):
            upgrade(client)
            prepare(client)
            client.call("reference", **AP)
            client.call("scan", milliseconds=25000)
            index.side_effect = OSError("index unavailable")
            service.send(client.channel, {"op": "monitor"})
            reply = service.receive(client.channel)
            self.assertIn("monitor interface index", reply["error"])
            self.assertFalse(reply["restored"])
            self.assertFalse(worker.result(timeout=2))
            self.assertEqual(["monitor interface"], station.close.return_value)
            self.assertNotIn(call("iw", "dev", "wpsmon0", "del"), station.change.call_args_list)

    def test_monitor_replaced_during_index_retry_is_never_configured_or_deleted(self):
        with self.station() as (station, index, _), patch.object(assessment.time, "sleep"):
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            index.side_effect = [OSError("temporarily unavailable"), 88, 88]
            with self.assertRaisesRegex(Missing, "replaced"):
                monitor.start()
            with self.assertRaisesRegex(Missing, "replaced"):
                monitor.remove()
            self.assertEqual([call("ip", "link", "set", "dev", CFG.adapter, "down"),
                              call("iw", "dev", CFG.adapter, "interface", "add", "wpsmon0", "type", "monitor")],
                             station.change.call_args_list)

    def test_monitor_uses_immediate_index_lookup_if_sysfs_read_fails(self):
        with self.station() as (station, index, _), patch.object(Path, "read_text", side_effect=OSError):
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            monitor.start()
            self.assertEqual(7, monitor.index)
            station.change.reset_mock()
            index.return_value = 88
            with self.assertRaisesRegex(Missing, "replaced"):
                monitor.remove()
            station.change.assert_not_called()

    def test_unidentified_monitor_is_never_claimed_later_by_name(self):
        with self.station() as (station, index, _), patch.object(Path, "read_text", side_effect=OSError):
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            index.side_effect = OSError("index unavailable")
            with self.assertRaisesRegex(Missing, "monitor interface index"):
                monitor.start()
            index.assert_called_once_with("wpsmon0")
            station.change.reset_mock()
            index.side_effect = None
            index.return_value = 88
            with self.assertRaises(Missing):
                monitor.remove()
            station.change.assert_not_called()

    def test_session_cleanup_retries_unverified_monitor_removal(self):
        with self.station() as (station, _, _), connection(station, DHCP_POLICY) as (client, worker):
            upgrade(client)
            prepare(client)
            client.call("reference", **AP)
            client.call("scan", milliseconds=25000)
            client.call("monitor")
            with patch.object(Path, "exists", side_effect=[True, False]):
                with self.assertRaisesRegex(Missing, "monitor removal unverified"):
                    client.call("station")
                self.assertTrue(worker.result(timeout=2))
            self.assertEqual(2, station.change.call_args_list.count(call("iw", "dev", "wpsmon0", "del")))
            station.close.assert_called_once()

    def test_monitor_removal_retry_rechecks_interface_identity(self):
        with self.station() as (station, index, _):
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            monitor.start()
            station.change.reset_mock()
            with patch.object(Path, "exists", return_value=True), self.assertRaisesRegex(Missing, "unverified"):
                monitor.remove()
            index.return_value = 88
            with self.assertRaisesRegex(Missing, "replaced"):
                monitor.remove()
            station.change.assert_called_once_with("iw", "dev", "wpsmon0", "del")

    def test_replaced_or_foreign_monitor_never_deleted(self):
        with self.station() as (station, index, command):
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            with patch.object(Path, "exists", return_value=True), self.assertRaisesRegex(Missing, "already in use"):
                monitor.start()
            station.change.assert_not_called()
            monitor.start()
            station.change.reset_mock()
            index.return_value = 88
            with self.assertRaisesRegex(Missing, "replaced"):
                monitor.remove()
            index.return_value = 7
            command.return_value = INFO.replace("wiphy 1", "wiphy 3")
            with self.assertRaisesRegex(Missing, "PHY"):
                monitor.remove()
            station.change.assert_not_called()

    def test_capture_rejects_unscoped_frames_and_off_channel_monitor(self):
        with self.station() as (station, _, command), patch.object(subprocess, "Popen") as launch:
            monitor = assessment.Monitor(station, dict(AP, op="reference"))
            monitor.observed = True
            monitor.start()
            for kwargs in ({"purpose": "router", "filter": ""}, {"purpose": "window"},
                           {"purpose": "window", "station": STATION, "duration": 999},
                           {"purpose": "control", "station": REFERENCE}, {"purpose": "other"},
                           {"purpose": "control", "station": "ff:ff:ff:ff:ff:ff"}):
                with self.assertRaises(Missing):
                    monitor.capture(Mock(), dict(kwargs, op="capture"), Mock())
            command.return_value = INFO.replace("2437", "2412")
            with self.assertRaisesRegex(Missing, "off the selected"):
                monitor.capture(Mock(), {"op": "capture", "purpose": "router"}, Mock())
            launch.assert_not_called()

    def test_shutdown_interrupts_stalled_monitor_transfer_before_client_disconnect(self):
        # Leave the client open without draining the evidence. The entire
        # capture cannot fit in the server socket's send buffer.
        sending = Queue()
        send_file = assessment.send_file

        def transfer(channel, stream, size):
            channel.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
            sending.put(channel)
            send_file(channel, stream, size)

        def capture(_command, *, stdout, **_kwargs):
            stdout.write(b"\0" * (1024 * 1024))
            return finished()

        with self.station() as (station, _, _), patch.object(subprocess, "Popen", side_effect=capture), \
                patch.object(assessment, "send_file", side_effect=transfer), \
                connection(station, DHCP_POLICY) as (client, worker):
            upgrade(client)
            prepare(client)
            client.call("reference", **AP)
            client.call("scan", milliseconds=25000)
            client.call("monitor")
            service.send(client.channel, {"op": "capture", "purpose": "router"})
            self.assertEqual(1024 * 1024, service.receive(client.channel)["ok"]["size"])
            with patch.object(signal, "signal") as register:
                service.install_shutdown_handler(sending.get(timeout=2))
            signum, handler = register.call_args.args
            self.assertEqual(signal.SIGTERM, signum)
            handler(signum, None)
            self.assertTrue(worker.result(timeout=2))
            station.change.assert_any_call("iw", "dev", "wpsmon0", "del")
            station.close.assert_called_once()
            handler(signum, None)  # A second stop after the channel closed is harmless.

    def test_aborted_window_kills_child_and_removes_monitor_before_restoration(self):
        process = finished()
        process.poll.return_value = None
        with self.station() as (station, _, _), patch.object(subprocess, "Popen", return_value=process) as launch, \
                connection(station, DHCP_POLICY) as (client, worker):
            upgrade(client)
            prepare(client)
            client.call("reference", **AP)
            client.call("scan", milliseconds=25000)
            client.call("monitor")
            service.send(client.channel, {"op": "capture", "purpose": "window", "station": STATION})
            client.channel.close()
            self.assertTrue(worker.result(timeout=2))
            self.assertIn("duration:120", launch.call_args.args[0])
            process.kill.assert_called_once()
            process.wait.assert_called_once()
            station.change.assert_any_call("iw", "dev", "wpsmon0", "del")
            station.close.assert_called_once()

    def test_short_scan_never_accepts_another_frequency_or_changes_reference(self):
        raw = f"BSS {SETUP.bssid}(on wlan0)\n\tfreq: 2412\n\tlast seen: 25 ms ago\n\tSSID: {CFG.hotspot}\n"
        cfg = radio.RadioConfig(CFG.adapter, CFG.hotspot, CFG.ssid)
        self.assertEqual(radio.AccessPoint(SETUP.bssid, "2412"), radio.scan_result(raw, 1, cfg, REFERENCE, channel="2412"))
        with self.assertRaisesRegex(radio.ScanFailure, "requested 2437 MHz, observed 2412 MHz"):
            radio.scan_result(raw, 1, cfg, REFERENCE, channel="2437")
        with self.assertRaisesRegex(Missing, "reference"):
            radio.scan_result(raw, 1, cfg, REFERENCE)
        with self.assertRaises(radio.ScanFailure):
            radio.scan_result(raw, 1, cfg, REFERENCE, reference_frequency="2437")
        reference = raw.replace(SETUP.bssid, REFERENCE).replace(CFG.hotspot, CFG.ssid)
        with self.assertRaisesRegex(Missing, "reference AP channel"):
            radio.scan_result(reference, 1, cfg, REFERENCE, reference_frequency="2437")

    def test_off_channel_match_cannot_hide_invalid_or_ambiguous_scan(self):
        setup = f"BSS {SETUP.bssid}(on wlan0)\n\tfreq: 2412\n\tlast seen: 5 ms ago\n\tSSID: {CFG.hotspot}\n"
        other = setup.replace(SETUP.bssid, STATION).replace("2412", "2437")
        changed = setup.replace(SETUP.bssid, REFERENCE).replace(CFG.hotspot, CFG.ssid)
        cfg = radio.RadioConfig(CFG.adapter, CFG.hotspot, CFG.ssid)
        for raw, message in ((setup + other, "duplicate"), (other + setup, "duplicate"),
                             (setup.replace("5 ms", "5000 ms"), "stale"),
                             (setup + changed, "reference AP channel"),
                             (setup.replace(CFG.hotspot, "other"), "another SSID")):
            with self.subTest(message=message), self.assertRaisesRegex(Missing, message) as error:
                radio.scan_result(raw, 1, cfg, REFERENCE, SETUP.bssid, reference_frequency="2437", channel="2437")
            self.assertNotIsInstance(error.exception, radio.ScanFailure)

    def test_off_channel_scan_requires_a_fresh_full_scan_before_association(self):
        setup = f"BSS {SETUP.bssid}(on wlan0)\n\tfreq: 2412\n\tlast seen: 5 ms ago\n\tSSID: {CFG.hotspot}\n"
        router = setup.replace(SETUP.bssid, REFERENCE).replace(CFG.hotspot, CFG.ssid).replace("2412", "2437")
        cfg = radio.RadioConfig(CFG.adapter, CFG.hotspot, CFG.ssid)
        with self.station() as (station, _, _), connection(station, DHCP_POLICY) as (client, worker):
            def scan(_deadline, *, channel=None):
                return radio.scan_result(setup if channel else router + setup, 1, cfg,
                                         station.reference_mac, reference_frequency=station.reference_frequency,
                                         channel=channel)

            station.scan.side_effect = scan
            upgrade(client)
            prepare(client)
            client.call("reference", **AP)
            with self.assertRaisesRegex(radio.ScanFailure, "2437 MHz, observed 2412 MHz"):
                client.call("scan", milliseconds=5000, channel="2437")
            station.join.assert_not_called()
            self.assertEqual([SETUP.bssid, "2412"], client.call("scan", milliseconds=25000))
            client.call("join")
            station.join.assert_called_once_with(SETUP)
            self.assertEqual([{"channel": "2437"}, {}], [c.kwargs for c in station.scan.call_args_list])
            client.close()
            self.assertTrue(worker.result(timeout=2))

    def test_off_channel_observation_invalidates_previous_join_target(self):
        with self.station() as (station, _, _), connection(station, DHCP_POLICY) as (client, worker):
            station.scan.side_effect = [SETUP, radio.ScanFailure("channel changed")]
            upgrade(client)
            prepare(client)
            client.call("reference", **AP)
            client.call("scan", milliseconds=25000)
            with self.assertRaises(radio.ScanFailure):
                client.call("scan", milliseconds=5000, channel="2437")
            with self.assertRaisesRegex(Missing, "fresh matching setup scan"):
                client.call("join")
            self.assertTrue(worker.result(timeout=2))
            station.join.assert_not_called()

    def test_terminal_operation_and_restoration_have_independent_results(self):
        for restored in (True, False):
            with self.subTest(restored=restored), self.station() as (station, _, _), \
                    connection(station, DHCP_POLICY) as (client, worker):
                station.scan.side_effect = Missing("duplicate setup SSID")
                station.close.return_value = [] if restored else ["NetworkManager or routing"]
                upgrade(client)
                prepare(client)
                client.call("reference", **AP)
                service.send(client.channel, {"op": "scan", "milliseconds": 5000, "channel": "2437"})
                self.assertEqual({"error": "duplicate setup SSID", "restored": restored}, service.receive(client.channel))
                station.close.assert_called_once()
                self.assertIs(restored, worker.result(timeout=2))
                self.assertEqual(b"", client.channel.recv(1024))
                station.join.assert_not_called()

    def test_failed_event_or_conflicting_link_stops_before_dhcp(self):
        station = radio.Radio(radio.RadioConfig(CFG.adapter, CFG.hotspot, CFG.ssid), Mock())
        station.frequencies = [SETUP.frequency]
        conflict = f"Connected to {SETUP.bssid} (on wlan0)\n\tSSID: wrong\n"
        with patch.object(station, "nm", return_value="10 (unmanaged)"), patch.object(station, "routing"), \
                patch.object(station, "change", return_value="failed to connect") as change, \
                patch.object(radio, "command", side_effect=["Not connected.", conflict]) as link, \
                patch.object(radio.time, "sleep") as sleep, patch.object(subprocess, "Popen") as launch:
            with self.assertRaisesRegex(Missing, "association not verified"):
                station.join(SETUP)
            link.assert_not_called()
            station.leave()
            change.return_value = ""
            with self.assertRaisesRegex(Missing, "association not verified"):
                station.join(SETUP)
            sleep.assert_called_once_with(0.5)
            self.assertEqual(2, link.call_count)
            station.leave()
            launch.assert_not_called()


class AcquisitionTests(unittest.TestCase):
    def test_lan_tools_accept_full_or_lan_policy_without_radio_or_monitor_tools(self):
        for policy in (DHCP_POLICY, LAN_POLICY):
            station = fake_radio()
            with self.subTest(policy=policy), patch.object(service, "check_dhcp_tool") as check, \
                    patch.object(assessment.shutil, "which", return_value="tool") as which, \
                    patch.object(Path, "exists", return_value=True), \
                    patch.object(radio, "command", return_value="Nmap version 7.95") as command, \
                    connection(station, policy) as (client, worker):
                self.assertEqual(3, client.call("hello"))
                self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
                self.assertEqual("Nmap version 7.95", client.call("tools"))
                self.assertTrue(worker.result(timeout=2))
                check.assert_called_once()
                command.assert_called_once_with("nmap", "--version")
                self.assertEqual([call("tcpdump"), call("nmap")], which.call_args_list)
                station.reserve_adapter.assert_not_called()

    def test_lan_rejects_other_identities_capabilities_and_profile_switches(self):
        for policy, operation, mac in ((POLICY, "lan_assessment", CFG.mac),
                                       (DHCP_POLICY._replace(adapter="-"), "lan_assessment", CFG.mac),
                                       (LAN_POLICY, "assessment", CFG.mac), (LAN_POLICY, "lan_assessment", STATION)):
            with connection(fake_radio(), policy) as (client, _), self.assertRaises(Missing):
                client.call(operation, gw_mac=mac)
        for request in ({"op": "reserve"}, {"op": "assessment", "gw_mac": CFG.mac},
                        {"op": "capture"}, {"op": "dhcp_check"}, {"op": "tools", "args": []},
                        {"op": "target", "ipv4": ADDRESS, "interface": "other"}):
            with patch.object(radio, "command") as command, connection(fake_radio(), DHCP_POLICY) as (client, _):
                self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
                service.send(client.channel, request)
                self.assertIn("error", service.receive(client.channel))
                command.assert_not_called()
        with connection(fake_radio(), DHCP_POLICY) as (client, _):
            upgrade(client)
            with self.assertRaises(Missing):
                client.call("lan_assessment", gw_mac=CFG.mac)

    def test_lan_target_and_subsequent_operations_are_bound_to_the_installed_neighbor(self):
        with patch.object(radio, "command", side_effect=lookups()), connection(fake_radio(), LAN_POLICY) as (client, _):
            self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
            self.assertEqual(WIRED, client.call("target", ipv4=ADDRESS))
        changed = {"dst": ADDRESS, "lladdr": STATION, "state": ["DELAY"]}
        for request in (NTP, UDP, dict(UDP, transport="Wi-Fi", phase="recheck", ports="123"),
                        {"op": "target", "ipv4": "192.0.2.99"}):
            with patch.object(subprocess, "Popen") as launch, \
                    patch.object(radio, "command", side_effect=lookups(neighbors=[changed])), \
                    connection(fake_radio(), LAN_POLICY) as (client, _):
                self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
                service.send(client.channel, request)
                self.assertIn("error", service.receive(client.channel))
                launch.assert_not_called()

    def test_lan_rejects_unapproved_profile_fields(self):
        for request in (dict(UDP, phase="recheck", ports="123"), dict(UDP, args=[]),
                        dict(UDP, phase="confirmation", ports="1,2"), dict(UDP, output="other.xml")):
            with self.assertRaises(Missing):
                assessment.udp_profile(request, Path("unused"), lan_only=True)

    def test_lan_rechecks_reject_bad_batches_and_unauthorized_fields_before_launch(self):
        recheck = dict(UDP, transport="Wi-Fi", phase="recheck", ports="1,2")
        for request in (dict(recheck, transport="Ethernet"), dict(recheck, args=[]),
                        dict(recheck, ipv4="192.0.2.99"), dict(recheck, link_mac=STATION),
                        dict(recheck, output="result.xml"), dict(recheck, timeout=900)):
            with self.subTest(request=request), patch.object(subprocess, "Popen") as launch, \
                    patch.object(radio, "command", side_effect=lookups()), \
                    connection(fake_radio(), LAN_POLICY) as (client, _):
                self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
                service.send(client.channel, request)
                self.assertIn("error", service.receive(client.channel))
                launch.assert_not_called()

    def test_lan_rejects_oversized_assessment_packet_before_target_lookup(self):
        with patch.object(radio, "command") as command, connection(fake_radio(), LAN_POLICY) as (client, _):
            self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
            packet = json.dumps(dict(UDP, transport="Wi-Fi", phase="recheck", ports="1")).encode()
            client.channel.send(packet.ljust(4097))
            self.assertIn("error", service.receive(client.channel))
            command.assert_not_called()

    def test_tool_preflight_stays_offline_and_checks_service_version(self):
        for version in ("7.40", "7.39"):
            with patch.object(service, "check_dhcp_tool") as check, patch.object(Path, "exists", return_value=False), \
                    patch.object(assessment.shutil, "which", return_value="tool"), \
                    patch.object(radio, "command", return_value="Nmap version " + version) as command, \
                    connection(fake_radio(), DHCP_POLICY) as (client, _):
                upgrade(client)
                if version == "7.40":
                    self.assertEqual("Nmap version 7.40", client.call("tools"))
                else:
                    with self.assertRaisesRegex(Missing, "7.40"):
                        client.call("tools")
                command.assert_called_once_with("nmap", "--version")
                check.assert_called_once()

    def test_fixed_target_and_fields_required_before_any_process(self):
        for request in (dict(UDP, ipv4="192.0.2.98"), dict(UDP, link_mac=STATION), dict(UDP, output="/any"),
                        dict(UDP, phase="probe"), dict(UDP, phase="confirmation", ports="1,3"),
                        dict(UDP, phase="recheck", ports="3"), dict(UDP, transport="any"),
                        dict(NTP, host="192.0.2.4"), dict(NTP, interface="other"), dict(NTP, filter="any")):
            with self.subTest(request=request), patch.object(subprocess, "Popen") as launch, \
                    patch.object(radio, "command", side_effect=lookups() + [json.dumps([ROUTE])]), \
                    connection(fake_radio(), DHCP_POLICY) as (client, _):
                upgrade(client)
                service.send(client.channel, request)
                self.assertIn("error", service.receive(client.channel))
                launch.assert_not_called()

    def test_profiles_bind_the_output_path_target_and_deadline(self):
        for lan_only in (False, True):
            cases = (
                ("Ethernet", "full", 1800),
                ("Wi-Fi", "full", 2100 if lan_only else 3600),
                ("Ethernet", "confirmation", 60),
                ("Wi-Fi", "confirmation", 60),
                ("Wi-Fi", "recheck", 120),
            )
            for transport, phase, seconds in cases:
                with self.subTest(lan_only=lan_only, transport=transport, phase=phase):
                    request = dict(UDP, phase=phase, transport=transport)
                    if phase != "full":
                        request["ports"] = "123" if phase == "confirmation" else "123,5353"
                    args, limit = assessment.udp_profile(request, Path("fixed.xml"), lan_only=lan_only)
                    self.assertEqual(["-oX", "fixed.xml", ADDRESS], args[-3:])
                    self.assertEqual(request.get("ports", "1-65535"), args[args.index("-p") + 1])
                    self.assertEqual(f"{seconds}s", args[args.index("--host-timeout") + 1])
                    self.assertEqual(seconds + 30, limit)

    def test_rechecks_reject_invalid_or_oversized_port_lists(self):
        for lan_only in (False, True):
            for ports in ("", "0", "2,1", "1,1", "1-4", "65536", "--help", "5 ", ",".join(map(str, range(1, 514)))):
                with self.subTest(lan_only=lan_only, ports=ports), self.assertRaises(Missing):
                    assessment.udp_profile(dict(UDP, phase="recheck", transport="Wi-Fi", ports=ports),
                                           Path("fixed.xml"), lan_only=lan_only)

    def test_udp_output_progress_and_private_path(self):
        xml = b"<nmaprun/>"

        def launch(command, *, stdout, stderr, **_kwargs):
            output = Path(command[command.index("-oX") + 1])
            self.assertEqual(0o600, output.stat().st_mode & 0o777)
            output.write_bytes(xml)
            os.write(stdout.fileno(), b"text")
            os.write(stderr.fileno(), b"error")
            return finished()

        def complete(_channel, _process, timeout, progress):
            self.assertEqual(3630, timeout)
            progress(40)
            return 0

        with patch.object(radio, "command", side_effect=lookups()), \
                patch.object(subprocess, "Popen", side_effect=launch), patch.object(assessment, "wait", complete), \
                connection(fake_radio(), DHCP_POLICY) as (client, worker):
            upgrade(client)
            service.send(client.channel, dict(UDP, transport="Wi-Fi"))
            self.assertEqual({"ok": {"elapsed": 40, "tail": len(xml)}}, service.receive(client.channel))
            self.assertEqual(xml, client.channel.recv(8192))
            self.assertEqual({"ok": {"code": 0, "sizes": [len(xml), 4, 5]}}, service.receive(client.channel))
            for data in (xml, b"text", b"error"):
                self.assertEqual(data, client.channel.recv(128))
            self.assertTrue(worker.result(timeout=2))

    def test_ntp_requires_readiness_and_explicit_collection(self):
        for lan_only in (False, True):
            with self.subTest(lan_only=lan_only):
                self.check_ntp_capture(lan_only)

    def check_ntp_capture(self, lan_only):
        process = finished()
        process.poll.side_effect = [None, 0, 0]
        data = f"IP {ADDRESS}.61000 > {HOST}.123: NTPv4, Client"
        process.communicate.return_value = data.encode(), b"1 packet captured"
        read, write = os.pipe()
        with os.fdopen(read, "rb") as stream, os.fdopen(write, "wb", buffering=0) as pipe, \
                patch.object(radio, "command", side_effect=lookups() + [json.dumps([ROUTE])]), \
                patch.object(subprocess, "Popen", return_value=process) as launch, \
                connection(fake_radio(), DHCP_POLICY) as (client, worker):
            process.stderr = stream
            pipe.write(b"tcpdump: listening on eth0, link-type EN10MB (Ethernet), snapshot length 262144 bytes\n")
            if lan_only:
                self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
            else:
                upgrade(client)
            service.send(client.channel, NTP)
            ready = service.receive(client.channel)
            args = launch.call_args.args[0]
            self.assertEqual({"ok": {"ready": True, "command": args}}, ready)
            self.assertIn("-p", args)
            self.assertIn(f"ether src {WIRED} and src host {ADDRESS} and dst host {HOST}", args[-1])
            self.assertIn("udp dst port 123", args[-1])
            process.communicate.assert_not_called()
            self.assertEqual([data, "1 packet captured"], client.call("collect"))
            self.assertTrue(worker.result(timeout=2))

    def test_multi_packet_evidence_preserves_stream_boundaries(self):
        for lan_only, recheck in ((False, True), (True, False), (True, True)):
            with self.subTest(lan_only=lan_only, recheck=recheck):
                self.check_evidence(lan_only, recheck)

    def check_evidence(self, lan_only, recheck):
        ports = ",".join(map(str, range(65024, 65536))) if recheck else "1-65535"
        xml = b"<nmaprun/>"
        output = bytes(range(251)) * 400
        diagnostics = b"diagnostics"

        def launch(command, *, stdout, stderr, **_kwargs):
            self.assertEqual(ports, command[command.index("-p") + 1])
            self.assertEqual("8ms", command[command.index("--scan-delay") + 1])
            self.assertEqual("120s" if recheck else "2100s", command[command.index("--host-timeout") + 1])
            self.assertEqual(not recheck, "-sV" in command)
            self.assertEqual(not recheck, "--defeat-icmp-ratelimit" in command)
            Path(command[command.index("-oX") + 1]).write_bytes(xml)
            os.write(stdout.fileno(), output)
            os.write(stderr.fileno(), diagnostics)
            return finished()

        neighbor = {"dst": ADDRESS, "lladdr": STATION, "state": ["REACHABLE"]}
        with patch.object(radio, "command", side_effect=lookups(neighbors=[neighbor])), \
                patch.object(subprocess, "Popen", side_effect=launch), \
                connection(fake_radio(), LAN_POLICY if lan_only else DHCP_POLICY) as (client, worker):
            if lan_only:
                self.assertEqual(6, client.call("lan_assessment", gw_mac=CFG.mac))
            else:
                upgrade(client)
            request = dict(UDP, transport="Wi-Fi", link_mac=STATION)
            if recheck:
                request.update(phase="recheck", ports=ports)
            client.channel.sendall(json.dumps(request).encode())
            streams = (xml, output, diagnostics)
            self.assertEqual({"ok": {"code": 0, "sizes": list(map(len, streams))}},
                             service.receive(client.channel))
            for data in streams:
                for offset in range(0, len(data), 32768):
                    self.assertEqual(data[offset:offset + 32768], client.channel.recv(32769))
            self.assertTrue(worker.result(timeout=2))
            self.assertEqual(b"", client.channel.recv(1))

    def test_terminate_children_on_timeout(self):
        process = finished()
        process.poll.return_value = None
        with patch.object(subprocess, "Popen", return_value=process), \
                patch.object(assessment.time, "monotonic", side_effect=[0, 10]), \
                self.assertRaisesRegex(Missing, "timed out"), assessment.child(["fake"], None, None) as active:
            assessment.wait(Mock(), active, 5)
        process.kill.assert_called_once()
        process.wait.assert_called_once()


if __name__ == "__main__":
    unittest.main()
