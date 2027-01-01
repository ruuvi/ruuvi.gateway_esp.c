# Test group 5.6-1: Unused Network and Logical Interfaces Are Disabled

Provision 5.6-1 — Status: **M F (p)**. Related IXIT: `IXIT 15-PhyIntf`, `IXIT 28-LogIntf`.

**Evidence status**: Unit C passed on 2026-12-13 over IPv4 on Ethernet and Wi-Fi. A separate
802.11 capture verified the absence of gateway WPS enrollee probes during both initialized
observations on channel 3. The earlier interface-status and physical-inspection results still apply.

---

## Test case 5.6-1-1 (conceptual)

**Purpose**: To conceptually assess whether every enabled physical network interface (
`IXIT 15-PhyIntf`) (`a`) and every network-accessible logical interface (`IXIT 28-LogIntf`) (`b`)
has a valid operational justification for being enabled.

---

### Test Units Conceptual Assessment Matrix

#### Test Unit A: Assessment of Physical Network Interfaces (`IXIT 15-PhyIntf`)

* **Requirement**: For each physical interface marked as "Enabled" in `IXIT 15-PhyIntf`, assess
  whether the declared "Description" provides a valid justification for its enabled status.

| Physical Interface ID (`IXIT 15-PhyIntf`) | Type                    | Declared Status         | Purpose & Functional Justification                                                                                                                                | Unit Verdict |
|:------------------------------------------|:------------------------|:------------------------|:------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **`PhyIntf-Ethernet`**                    | Network / Physical Jack | **Enabled**             | **Valid Justification.** Primary physical backhaul required for streaming BLE telemetry to cloud servers and local configuration.                                 |   **PASS**   |
| **`PhyIntf-WiFi`**                        | Network / Air Interface | **Enabled** (On-Demand) | **Valid Justification.** Secondary wireless backhaul and transient setup wizard access point.                                                                     |   **PASS**   |
| **`PhyIntf-BLE-nRF52`**                   | Network / Air Interface | **Enabled**             | **Valid Justification.** Essential for scanning and ingesting BLE broadcast advertisements from environmental sensors. Enforces Rx-Only connectionless operation. |   **PASS**   |
| **`PhyIntf-BLE-ESP32`**                   | Air Interface           | **Disabled**            | **Minimized Attack Surface.** Bluetooth macro inside ESP32 SoC is completely disabled in software and compiled out.                                               |   **PASS**   |
| **`PhyIntf-SWD-nRF52`**                   | Internal PCB Pads       | **Disabled** (Runtime)  | **Minimized Attack Surface.** SWD debug pins are remapped to standard GPIOs post-boot, electrically disabling runtime debugging.                                  |   **PASS**   |
| **`PhyIntf-USB`**                         | Physical Port           | **Enabled**             | **Valid Justification.** Primary power delivery and passive, read-only diagnostic console log output. Reflashing requires hardware pin strapping.                 |   **PASS**   |

* **Unit A Verdict**: **PASS**

#### Test Unit B: Assessment of Network-Accessible Logical Interfaces (`IXIT 28-LogIntf`)

* **Requirement**: For each logical interface marked as "Enabled" (or "Active on-demand") and
  accessible via a network interface in `IXIT 28-LogIntf`, assess whether its operational purpose
  provides a valid justification.

| Logical Interface ID (`IXIT 28-LogIntf`) | Network Access Vector                                       | Operational State & Status      | Purpose & Functional Justification                                                                                                                                                                   | Unit Verdict |
|:-----------------------------------------|:------------------------------------------------------------|:--------------------------------|:-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **`LogIntf-HTTP-Server`**                | Local LAN / Port 80                                         | Enabled                         | **Valid Justification.** Primary inbound local administrative interface for Web-UI setup, REST API endpoints, and cloud target configuration.                                                        |   **PASS**   |
| **`LogIntf-mDNS-Responder`**             | Local LAN / UDP Port 5353                                   | Enabled while network-connected | **Valid Justification.** Resolves the configured hostname under `.local` and advertises `_http._tcp` on TCP Port 80 for local management service discovery. It does not accept configuration writes. |   **PASS**   |
| **`LogIntf-Cloud-HTTPS-Telemetry`**      | WAN / TCP Port 443                                          | Enabled                         | **Valid Justification.** Core device functionality for sending periodic sensor telemetry data to Ruuvi Cloud backend via encrypted TLS.                                                              |   **PASS**   |
| **`LogIntf-Cloud-HTTPS-Status`**         | WAN / TCP Port 443                                          | Enabled                         | **Valid Justification.** Outbound operational heartbeat and health diagnostic reporting to cloud infrastructure.                                                                                     |   **PASS**   |
| **`LogIntf-FW-Update-Client`**           | WAN / TCP Port 443                                          | Enabled                         | **Valid Justification.** Outbound polling for security patches and downloading cryptographically signed OTA binaries.                                                                                |   **PASS**   |
| **`LogIntf-Time-NTP-Client`**            | WAN / server UDP Port 123; dynamic local source 49152-65535 | Enabled                         | **Valid Justification.** Required to synchronize system wall-clock time for valid TLS certificate validation. The local source port may change after reboot or SNTP restart.                         |   **PASS**   |
| **`LogIntf-Network-DHCP-Client`**        | Local LAN / UDP Ports 67, 68                                | Enabled                         | **Valid Justification.** Essential network client to dynamically obtain IP address assignments from local gateways.                                                                                  |   **PASS**   |
| **`LogIntf-Network-DNS-Client`**         | Local LAN / UDP Port 53                                     | Enabled                         | **Valid Justification.** Essential network client to resolve domain names for telemetry endpoints and update servers.                                                                                |   **PASS**   |
| **`LogIntf-Hotspot-DHCP-Server`**        | Local Wireless AP / UDP Ports 67, 68                        | Transient (On-Demand)           | **Valid Justification.** Assigns addresses to setup clients while the hotspot is active.                                                                                                          |   **PASS**   |
| **`LogIntf-Hotspot-DNS-Server`**         | Local Wireless AP / UDP Port 53                             | Transient (On-Demand)           | **Valid Justification.** Transient setup AP DNS server for captive portal redirection; automatically terminates upon setup completion.                                                               |   **PASS**   |
| **`LogIntf-WiFi-WPS-Client`** | Local 802.11 management frames | Transient during provisioning | **Valid Justification.** The ESP32 enrollee supports Wi-Fi setup. It can start automatically with an empty configuration or on request during setup. | **PASS** |
| **`LogIntf-Custom-HTTP-Telemetry`**      | Network Path                                                | Disabled                        | **Minimized Attack Surface.** Disabled by default; active strictly when configured by administrator.                                                                                                 |   **PASS**   |
| **`LogIntf-Custom-Stream-Telemetry`**    | Network Path                                                | Disabled                        | **Minimized Attack Surface.** Disabled by default; active strictly when custom MQTT/WS profiles are provisioned.                                                                                     |   **PASS**   |

* **Unit B Verdict**: **PASS**

---

## Test case 5.6-1-2 (functional)

**Purpose**: To functionally verify that interface statuses match `IXIT 15-PhyIntf` and
`IXIT 28-LogIntf` (`a`), and to verify through physical inspection and network scanning that no
undocumented physical interfaces (`b`) or logical network interfaces (`c`) are accessible on the
DUT.

---

### Test Units Functional Assessment Matrix

The [Unit C runner at `13d49fb7`](https://github.com/ruuvi/ruuvi.gateway_esp.c/blob/13d49fb7e590c7c6273c16787ed75a3da6411ef7/cra/303645/tests/test_5_6_1_2_c.py)
checked a Ruuvi Gateway running firmware `v1.17.7` (nRF52 `v2.0.0`) on 2026-12-13 from
15:49 to 16:46 UTC. All 28 steps completed in 57 min 39 s and all 32 recorded outcomes
passed. The runner checked the [IXIT 28 inventory](https://github.com/ruuvi/ruuvi.gateway_esp.c/blob/7138d16ea231b81c17885fa2cc5b06fe97f0ba96/cra/303645/ixit_28-LogIntf.md)
with factory-default LAN authentication and the setup hotspot closed in both initialized states.

#### IPv4 listener checks

On each transport the runner checked TCP and UDP ports 1–65535. Only HTTP on TCP/80 and
mDNS on UDP/5353 responded as listeners. A direct DNS-SD query confirmed `_http._tcp.local`.
The first Wi-Fi TCP recheck resolved all 125 initially indeterminate ports. On each transport
a captured outbound request to UDP/123 identified the remaining `closed|filtered` port as
the SNTP client source. The separate [5.5-5 Unit B run](Self_Assessment_Test_Group_5_5-5.md)
observed another source port, UDP/55296.

| Initialized state | SNTP source | LAN | WPS enrollee probes | Reference beacons | Longest beacon gap | WPS |
|:------------------|:------------|:---:|--------------------:|------------------:|-------------------:|:---:|
| Ethernet | UDP/55345 | **PASS** | 0 | 1,105 | 0.871 s | **PASS** |
| Wi-Fi station | UDP/55348 | **PASS** | 0 | 1,001 | 1.973 s | **PASS** |

The hotspot DHCP/DNS and disabled custom-telemetry checks passed. The runner restored and
verified the original NTP settings after each transport, then verified authenticated Ethernet
access and the original public configuration. The lab Wi-Fi profile was already saved.
Returning to Ethernet retains the station profile.

#### WPS observation and scope

During setup the runner requested WPS on the gateway while router WPS stayed inactive.
In six seconds the monitor captured 9 enrollee probes from the gateway station and 42
reference beacons. This positive control demonstrated that the monitor could detect the
gateway's WPS discovery traffic.

Both 120-second observations on channel 3 (2422 MHz) passed on the first attempt. The
monitor reported zero drops and no ambiguous frames. The maximum reference beacon gap
stayed below the 3 s limit in both windows, including their boundaries. These results cover
the two initialized intervals on that channel. They do not establish inactivity on other
channels, during provisioning or outside those intervals.

The [runner PR](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1685) summarizes the private
run log `test_5_6_1_2_c_20261213T154900.760704Z.log`. The log records these SHA-256
digests for the initialized captures.

| Capture | SHA-256 |
|:--------|:--------|
| Ethernet | `1c3262ed4a1e4fd1648cbac7c8b9289e8019e6eb1a01fd0d5ed24fce295ae28d` |
| Wi-Fi station | `d6b23bd75914b8968d08ed7bde073e465ef2c5bcb44132a5f8f1fdcbf11072e5` |

The earlier [Ethernet-only run at `87c3c092`](https://github.com/ruuvi/ruuvi.gateway_esp.c/blob/87c3c0925248dc59cb6a6001237914dd9208bb62/cra/303645/tests/test_5_6_1_2_c.py)
on 2026-12-11 passed its 12 checks and identified UDP/55298 as the SNTP source. It supplied
no radio evidence. Its local log is `test_5_6_1_2_c_20261211T174855.568410Z.log`
(SHA-256 `313e08c8ea6f39947a956e0174fee1d90b81b886e1fc0aea045ef9ed5f92e276`).

#### Functional results by unit

| Test Unit / Verification Focus               | Assessment Methodology & Evidence Basis                                                            | Retained Observations / Live-DUT Results                                                                                                                                                                  | Unit Verdict |
|:---------------------------------------------|:---------------------------------------------------------------------------------------------------|:---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **Unit a: Interface Status Matching**        | Protocol testing and network interface state checks during startup, setup, and operational phases. | Interface statuses match IXIT declarations. ESP32 BLE emits no advertisements; nRF52 SWD pins do not respond to debug probes post-boot.                                                                              |   **PASS**   |
| **Unit b: Undocumented Physical Interfaces** | Hardware disassembly, PCB trace inspection, and RF spectrum analyzer sweeps (2.4 GHz).             | Physical inspection confirms mainboard trace mapping matches `IXIT 15-PhyIntf`. RF sweeps detect only expected Wi-Fi and passive BLE signals.                                                                        |   **PASS**   |
| **Unit c: Undocumented Logical Interfaces** | IPv4 TCP/UDP checks, DNS-SD, SNTP correlation and separate 802.11 captures. | Only documented listeners responded on Ethernet and Wi-Fi. Neither initialized window contained a gateway WPS enrollee probe. | **PASS** |

**Functional verdict**: **PASS**. Units a and b retain their prior results. Unit c passed
on both tested transports within the radio observation scope above.

---

## Summary Matrix for Test Case 5.6-1-1 & 5.6-1-2

| Test Case             | Purpose / Focus                        | Assessment Summary                                                                                                               | Unit Verdict |
|:----------------------|:---------------------------------------|:---------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **5.6-1-1 Unit a**    | Justification of Physical Interfaces   | All enabled physical/air interfaces have valid functional justifications; unused macros are disabled.                            |   **PASS**   |
| **5.6-1-1 Unit b**    | Justification of Logical Interfaces    | HTTP management, mDNS discovery, transient setup services, and outbound clients have source-derived operational justifications.  |   **PASS**   |
| **5.6-1-2 Units a-b** | Interface Status / Physical Inspection | Prior interface-status and physical-inspection results retained; no new mDNS/SNTP functional coverage asserted.                  |   **PASS**   |
| **5.6-1-2 Unit c** | Logical interface checks | HTTP, mDNS and the outbound SNTP client matched IXIT 28 on both transports. Both WPS observations passed on 2422 MHz. | **PASS** |

---

## Group Summary

The conceptual assessment supports the operational justifications required by Mandatory Provision
5.6-1 of `ETSI EN 303 645`. All enabled
physical interfaces (`PhyIntf-Ethernet`, `PhyIntf-WiFi`, `PhyIntf-BLE-nRF52`, `PhyIntf-USB`) and
logical interfaces (`IXIT 28-LogIntf`) have valid functional justifications. Unnecessary
interfaces—such as the ESP32 BLE radio macro and post-boot SWD debug pads—are completely disabled.
The 2026-12-13 run confirmed the documented listeners and transient WPS behavior in the
tested Ethernet and Wi-Fi configurations.

**Group Verdict**: **PASS** based on the conceptual assessment, the retained results for
functional Units a and b, and the scoped LAN and WPS evidence for Unit c.
